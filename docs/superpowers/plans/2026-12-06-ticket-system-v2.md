# Ticket System V2 implementation plan

Date: 2026-12-06
Status: active; implementation authorized by owner, no commit/push/deployment authorized
Repository: `Aedwon/marwie-server-bot`
Target: isolated bot-only worktree based on `main` (suggested branch `feature/ticket-v2-minimal`)
Intended location: `docs/superpowers/plans/2026-12-06-ticket-system-v2.md`
Spec: `docs/superpowers/specs/2026-12-06-ticket-system-v2.md`
Decisions: `docs/superpowers/decisions/2026-12-06-ticket-system-v2.md`
Audited local main: `26fbbbc212d4b86961e7687ec22faa215f458025` (remote main `c6ad745548597c189ad9fe8bf1f75f451a40c9b0` is four commits behind; no push authorized)
Website baseline for compatibility only: `7d55392cf5a2808d3456b561191f5f08d9a62dbb`
Expected migration head: `20261119_0011`

## Goal

Deliver the minimum private-ticket workflow approved in the revised spec, for approximately twelve tickets per year. Fix privacy, duplicate creation, incorrect state transitions, incomplete transcripts and recovery before improving the interface. Use existing Discord channels, local SQLite and the existing bot architecture. No paid services or helpdesk features.

## 1. Preconditions and stop gates

The spec and decision record accompany this plan. The appended planning-review report is advisory; the independent post-implementation review remains mandatory. Place all three in their intended repository locations in the isolated workspace before code work; verify the spec is the revised minimal version, not the earlier larger V2. The owner subsequently authorized implementation in this isolated workspace; commit, push and deployment remain unauthorized. Follow `AGENTS.md`, `CLAUDE.md`, `SUBAGENTS.md`, the linked V1 spec/plan, the foundation, confirmation and current local-hosting decisions. This plan supersedes only ticket-specific V1 behavior once approved. The older Neon/Control decision is relevant to interface compatibility, not permission to migrate the bot database or reconnect the website.

**Read-only preflight (first implementation task, after authorization):**

1. Check HEAD, working tree, migration graph and dependency versions. If `main` changed, inspect the diff and revalidate the plan. If the migration head differs, stop and amend the plan. Do not use the active production checkout as a worktree.
2. Identify the actual deployment database and current role/channel mappings through authorized metadata inspection. Do not open routine ticket contents, secrets, tokens or private conversation bodies. Determine whether any tickets, legacy panels, incomplete operations or duplicates exist; list counts, statuses and identifiers only in a restricted report. Record actual support-role and private log readiness, member-cache limitations, Message Content intent in both bot settings and the Developer Portal, current background-task settings, and whether Control is connected. Do not assume the October 2026 fresh-deployment decision proves the December database is empty.
3. Verify a separate nonproduction Discord guild, dedicated test bot token and distinct test database. Do not change production role permissions, create test tickets in the real server or use the production token in CI. Confirm the operator will supply live readiness inputs before release. A missing live resource blocks rollout and actual Discord smoke tests, not offline unit-test design.
4. Back up the current database using SQLite's backup mechanism or a fully stopped service; do not copy an active database file without its committed WAL state. Verify restore and integrity on an isolated copy before the production upgrade. Store restricted backups outside the repository; never put sensitive content in issue comments, test fixtures or logs.
5. Establish the baseline full verification gates on the isolated branch. Record actual command results. If an unrelated test already fails, stop and report; do not repair unrelated features under this plan. Measure the old interaction path in the test guild, not the live server, using the same connection and a small repeatable sample. Do not expose real ticket content.
6. Check the installed discord.py APIs and HTTP retry behavior, including permission edits for uncached/departed members, persistent select registration, message send limits/nonce support, and create-channel retry semantics. Validate using synthetic test guild objects and fault injection. Discord cannot provide a transaction covering channel creation and SQLite. Do not claim exactly-once Discord POST delivery; recovery must detect uncertain or duplicated effects and stop for operator repair. Do not add private HTTP-client monkeypatches or bypass rate limits without an amended plan.

**Hard stop:** If the spec and plan conflict, required policy files are absent, the current schema or relevant source differs materially, an additional dependency or out-of-scope file is needed, or a privacy invariant cannot be met, stop and update the plan/spec with owner approval as applicable. If authorization for any live operation is absent, leave it unperformed. Do not alter production settings to make tests pass.

## 2. Implementation contract for the implementing agent

### 2.1 Persistence and state

Use `Ticket`, `TicketType` and `TicketEvent` as the canonical records. Keep legacy stable IDs, channel IDs, type keys, timestamps and event rows. Permit a null channel ID for provisioning tickets. A ticket reference is allocated before any Discord call. Add only these ticket-specific persistence concepts (names below are proposed, not permission to add unrelated tables):

| Record | Minimum fields / invariant |
| --- | --- |
| Existing ticket | Existing fields plus nullable channel ID, canonical header message ID, privacy-approved role ID, expected version, pending action kind/phase/actor, stable operation marker, pending intake subject/description until header is verified, safe error/status metadata. Use explicit state names or constrained values. |
| Active slot | Primary key `(guild_id, opener_id)`; references one ticket or is an explicit legacy-conflict sentinel. A provisioning/open/claimed/pending-close/pending-reopen ticket must occupy the slot. Never use a nullable unique key as the sole duplicate protection. |
| Per-guild ticket state | Canonical panel channel/message ID and pending publish marker; reviewed role/log mappings; configuration serialization/version guard; role/log reconciliation needed flag or equivalent. No content. |
| Closure/export | Closure event reference, immutable ticket/guild and close generation; delivery/coverage outcome, capture boundary/count, restricted destination and numbered part references, safe retry metadata. A new export attempt has its own ID; a reopen never overwrites prior closure data. |

Use existing ticket events for state transitions, actor and safe operational history. Do not introduce a generic job/outbox framework. A small set of typed operation fields and bounded recovery functions is enough. The temporary form payload must survive provisioning crashes; clear it only after a verified header or a conclusively failed creation that has been released. Keep sensitive fields out of global logs and snapshots. If using a single structured column for pending metadata, validate it through typed domain records and persist it transactionally.

**Serialization:** use the active-slot primary key for reservation uniqueness and a database write-first guard on the per-guild ticket state for operations that read then mutate shared config/limits. Ensure the guard row is safely initialized, including on an empty database. Use the database's transaction semantics, not a process lock alone, for uniqueness across sessions; a conditional update of the guard row acquires a writer/row lock before checking the enabled-type count or member reservation. Respect explicit caller-owned AsyncSession when Control batches DB-only updates. Use read_session() for reads and unit_of_work(immediate=True) for SQLite write-first operations; use a durable per-guild row lock or conditional write on PostgreSQL. Preserve the optional session keyword in existing ticket-type APIs. On SQLite busy/snapshot conflict or a unique conflict, roll back cleanly, then re-read the authoritative winning slot or return a retryable failure. Never swallow an integrity error inside a poisoned caller-owned transaction. PostgreSQL must preserve the same locking/constraint semantics; do not assert portability until exercised. Avoid broad changes to shared database session management.

Use a per-guild and per-ticket in-process async lock only to serialize Discord-side execution in the supported single local bot process; durable expected-state/version checks still guard domain writes. Explicitly reject concurrent bot deployments against one guild/database as unsupported operational configuration. Commit the intent before leaving a DB transaction. No database transaction remains open during a ticket Discord mutation. Use conditional updates and event inserts in the same short transaction; stale callers return the current outcome without writing another transition. Recovery honors the same locks and guards. For bot-managed role/log/category remaps and intake/type changes, coordinate the configuration commit with the guild lock used by reservation and sensitive Discord sends. Acquire locks in a single documented order (guild before ticket; acquire neither while a database transaction is already held). Keep DB transactions inside the relevant lock, never across Discord requests. A Control page save acquires the guild guard before its DB-only transaction. Long transcript reads do not hold the guild lock; reacquire and verify the current approved destination immediately before each send. External Discord administrator changes can still race; detect drift on verification and block further disclosures.

| Current state | Action | Required outcome |
| --- | --- | --- |
| No slot | Open | Reserve unique slot + provisioning ticket with marker; no Discord call for a losing request. |
| Provisioning | Verified channel/header | Finalize open, retain slot, record opened event; track notification separately. |
| Provisioning | Definitive failure before any channel exists | Record failure, release only after authoritative absence and no request can still complete; no fabricated opened/closed event. |
| Open, unassigned | Claim | Set eligible assignee only once, append claim event; repeated or losing request reports existing assignee. |
| Open/claimed | Close | Persist pending close, keep slot, perform and verify access restriction; commit closure event/export intent and release slot. |
| Closed | Retry transcript | Operate on selected closure, record new attempt; block reopen while export work remains in progress or uncertain. |
| Closed | Reopen | Atomically acquire member slot, verify current membership and channel; persist intent; restore access and verify before open, clear assignment and current closure summary while preserving events/exports. |
| Any registered channel state | Confirmed manual deletion | Mark missing/deleted once, preserve history; release matching slot only. Never set a synthetic successful close or create a replacement conversation. |
| Any | Forbidden/transient/ambiguous Discord result | Keep intent/slot and safe failure status; no false success or blind destructive repair. |

After a close with a failed terminal export, a later staff reopen is allowed if no export is still running or ambiguous; preserve the failed result. Old content remains in the source channel. A departed opener is not proof the channel disappeared. A support-role opener may retain access to the restricted archive through that role even after losing access to the ticket channel; make that limitation clear. For an Administrator/server-owner opener, explicitly set the deny and verify the overwrite, but disclose that Discord privilege bypass remains; do not claim access was removed. If that policy cannot be satisfied safely, require administrator repair and keep the slot.

### 2.2 Privacy and configuration invariants

- New channels get a full explicit overwrite set in the create call: deny `@everyone`; allow opener, designated support role and bot as necessary. No inherited unrelated grants or synchronized permission replacement. Deny ordinary opener/support-role creation of public/private threads and unintended invite/webhook management in ticket channels, using explicit overwrites where applicable. Administrator bypass remains possible. Do not build thread handling; if legacy or administrator-created threads contain ticket material, flag the limitation and require manual preservation before deletion. Verify role, category and log guild identity and bot capability before creating; bot must be able to view, send, read history, attach files in logs, manage channels/overwrites as needed, and actually notify the designated role. A mention is not proof of notification if the role cannot be pinged. Never mention everyone/here or arbitrary user-supplied IDs.
- Validate restricted log access structurally, not by sampling cached members: default-role view denied, no unrelated role/member allow grants, support and bot effective access, no public/general-log collision. Discord Administrator/owner bypass is disclosed. Use fresh channel/role data at content disclosure and verify actual bot capability. Reject uncertainty and unexpected member/role grants; no automatic widening of old ACLs. Native admins can always change settings outside the bot; the bot cannot guarantee privacy against later administrator mutations.
- Add `ticket_support_role` as a role-valued `ResourceKey`. Use existing `/setup role`; reject `@everyone` and invalid/cross-guild targets. Do not create or guess a staff role in auto-setup. Central readiness evaluation compares current mappings with reviewed mappings, checks the current category, role and log on each intake/content disclosure, and checks retained channel ACLs and all known current/historical log destinations during readiness review and recovery. Changes to role/log mappings invalidate readiness; do not scan all historical channels on each normal interaction when the reviewed mappings are unchanged. Retain previous approved role and used destination IDs so a remap cannot conceal old access. Missing or unverifiable historical destinations require administrator review; confirmed deleted channels need no ACL review. Staff manually reconcile Discord access, then explicitly confirm readiness through the repair command. No bulk ACL changes or silent migration widening. If a legacy support role is unknown, require explicit review of actual retained channels/logs; do not infer access was safe.
- Staff authorization is current support role or Administrator, not Manage Channels/Moderate Members alone. Verify fresh actor membership/roles on consequential actions, including after confirmation and before external effect. Opener cannot claim their own ticket. Ordinary users cannot invoke any staff operation. Bind interactions to guild, ticket/channel, canonical bot-authored message and expected version/closure; old IDs may route through validated compatibility logic but must never bypass it. Treat stale modal/selector submissions as untrusted.
- `CUTOVER_READ_ONLY` blocks all ticket mutations, including legacy components, modal submits, repair, listeners, Control and recovery. Disabled background tasks block automatic startup/reconnect recovery and deferred background work. Do not silently schedule an export that cannot run; record the pending result and tell staff how to retry when permitted. Intake pause blocks new reservations, not otherwise safe staff work on existing tickets. Recheck enabled/type/mapping state at reservation and before sending sensitive content. Recheck before every retry or permission mutation. If a role change occurs after an intent is reserved, hold it for repair rather than disclosing content under stale configuration.

### 2.3 External effects and recovery

Use a stable non-sensitive marker in channel topic and bot-authored message content/footer for panel/header/exports. Persist a distinct attempt marker before external writes. Use bounded authoritative reads and durable references to adopt a unique matching safe channel/message. A cache miss, Forbidden, incomplete guild list or API error is not absence. For an uncertain send/create, inspect matching objects (including bot author, guild, expected destination, operation marker and privacy) before any retry. If multiple matches or no proof of final failure, stop and expose a repair reference. Never automatically delete a duplicate or retry an ambiguous POST. Where the library itself retries ambiguous POSTs, test and detect duplicate markers; do not promise the platform guarantees exactly one channel. If a safe single-attempt approach is not supported, stop for plan review before making a new API dependency or unsupported transport change.

Run recovery only on startup after Discord is ready, reconnect/resume, explicit administrator repair, and completion of a user-initiated operation; no recurring scanner. Coalesce overlapping ready/resume events; bound work and yield to other features. If a pass is incomplete, retain pending state and surface the repair reference. Handle channel-deletion events idempotently. If the bot is disconnected or disabled for maintenance, do not write or issue Discord mutations. A header or role-notification failure leaves a recoverable active ticket. Use one header message containing the controlled role notification for initial delivery where possible; record header existence separately from actual notification success. Do not ping the role again on header edits, recovery or a normal reopen. Require an explicit retry only after a confirmed failed notification; ambiguous delivery remains blocked pending inspection.

### 2.4 Transcript contract

Export only after verified close (including the disclosed administrator exception). Record a capture boundary and closure/attempt ID before reading history. Record the absence or presence of related threads when ascertainable; any ticket content outside the parent-channel export requires manual preservation, not an automated thread exporter. Paginate all available history in chronological order (no 500 cap), with bounded memory and numbered UTF-8 parts sized below the actual guild/bot upload limit. Preserve message IDs, authors, timestamps, multiline content, relevant embeds/replies and attachment metadata/URLs. Treat known unavailable content, missing permissions, disabled required Message Content intent, interrupted pagination, missing pages and failed parts as incomplete. Do not infer that every empty message is missing; legitimate nontext messages must be represented explicitly. Deleted-before-capture messages cannot be recovered. No HTML or automatic attachment-byte storage. Never fetch arbitrary external URLs. Export body/temporary files are restricted; do not leave them permanently on disk; clean up temporary files on failure and restart.

Do not claim a transactional snapshot of Discord history: staff may edit/add/delete during export. Describe capture time/boundary and limitations, and require manual comparison before deletion. Persist delivery status independently of closure. Send each part to an independently verified restricted log with stable part marker and expected bytes/count or digest. Verify bot-authored message references and uploaded attachment metadata against expected parts before marking delivered; distinguish verified upload from manual readable-content/attachment verification. If the destination changes mid-export, stop and retain prior references; do not silently send sensitive material to a new log. If a send is ambiguous, inspect existing matching parts before retry; never overwrite a verified old export record. If the process dies after sending some parts, either recover exact references for the same attempt or start an explicitly new attempt after resolving ambiguous sends. Never merge mismatched captures into a supposedly complete transcript. Retry closed tickets even if a previous attempt succeeded but staff need a refreshed export. Preserve the source channel. No Delete command, retention policy or automatic cleanup.

## 3. File table

Paths are relative to the repository root. New files are proposed and must not overwrite meaningful existing content. Changes outside this list require a plan amendment before work. Keep business rules in services, Discord I/O in a small coordinator and persistence in the repository; do not rewrite unrelated modules.

| Path | Action | Purpose |
| --- | --- | --- |
| `docs/superpowers/specs/2026-12-06-ticket-system-v2.md` | create | Approved revised spec, not expanded V2. |
| `docs/superpowers/decisions/2026-12-06-ticket-system-v2.md` | create | Scope and material choices. |
| `docs/superpowers/plans/2026-12-06-ticket-system-v2.md` | create | This plan. |
| `src/marwie_bot/db/models.py` | modify | Ticket state, reservation, panel and closure/export records. |
| `migrations/versions/20261206_0012_ticket_v2.py` | create | Additive data-preserving migration from expected head. |
| `src/marwie_bot/features/tickets/service.py` | modify | Typed records, validation, state and reservation policy. |
| `src/marwie_bot/features/tickets/repository.py` | modify | Short atomic transitions, migration-compatible reads, operation metadata and durable slots. |
| `src/marwie_bot/features/tickets/permissions.py` | create | Explicit ACLs, current staff auth, readiness, safe log and access verification. |
| `src/marwie_bot/features/tickets/operations.py` | create | Small shared Discord coordinator: create/close/reopen, panel/header, repair and recovery. |
| `src/marwie_bot/features/tickets/transcript.py` | create | Paginated text capture, bounded delivery and verified outcomes. |
| `src/marwie_bot/features/tickets/cog.py` | modify | Thin commands, shared operation invocation, listener/startup wiring. |
| `src/marwie_bot/features/tickets/views.py` | modify | Persistent panel/header views, intake and close modal, ephemeral retry responses. |
| `src/marwie_bot/config/resources.py` | modify | Typed support-role mapping. |
| `src/marwie_bot/features/configuration/cog.py` | modify | Support-role mapping validation and ticket readiness/refresh guidance; keep existing confirmation. |
| `src/marwie_bot/features/configuration/service.py` | modify if needed | Shared typed validation without Discord/network I/O; no broad config rewrite. |
| `src/marwie_bot/features/message_logs/cog.py` | modify | Fail-closed exclusion of ticket channels, related threads and transcript logs as sources or destinations. |
| `src/marwie_bot/features/control_plane/executor.py` | modify | Shared ticket validation/refresh, current auth and maintenance guard. |
| `src/marwie_bot/features/control_plane/cog.py` | modify if needed | Wire shared coordinator without a second worker. |
| `src/marwie_bot/features/control_plane/page_save_executor.py` | modify if needed | Ticket-specific DB-only saves use prevalidated actor/config; no Discord mutation inside transaction. |
| `src/marwie_bot/features/control_plane/snapshot.py` | modify if needed | Keep existing schema/type metadata compatible; exclude sensitive ticket content, avoid new web feature. |
| `src/marwie_bot/features/analytics/service.py` | modify if needed | Preserve existing event-based reporting and export v2. |
| `src/marwie_bot/features/analytics/repository.py` | modify if needed | Preserve existing event semantics; no new analytics. |
| `src/marwie_bot/features/analytics/telemetry_filter.py` | modify if needed | Preserve default-deny passive privacy; exclude durable ticket identities even after remaps. |
| `src/marwie_bot/features/analytics/cog.py` | modify if needed | Exclude provisioning marker and thread-parent marker before passive telemetry collection. |
| `src/marwie_bot/runtime.py` | modify | Shared runtime composition and injected ticket callbacks; no cross-cog lookup. |
| `tests/test_stage5_durability_migrations.py` | modify if needed | Preserve existing failure/duplicate/dispatch assertions; adapt mocks to verified-intent workflow. |
| `tests/test_analytics_read_model.py` | modify if needed | Preserve authoritative event-based lifecycle and window tests. |
| `tests/test_analytics_workflows_wave9.py` | modify if needed | Preserve legacy aggregate compatibility. |
| `tests/test_analytics_control_export.py` | modify if needed | Preserve v2/legacy Control export contract. |
| `tests/test_message_logs.py` | modify if needed | Preserve hardened cache/source/destination/attachment/read-only tests. |
| `tests/test_passive_telemetry.py` | modify if needed | Extend exclusion regressions; never collect ticket data. |
| `tests/test_runtime_composition.py` | modify if needed | Verify injected shared runtime dependencies. |
| `tests/test_control_utilities_r1.py` | modify if needed | Preserve existing ticket type and explicit-session behavior. |
| `tests/test_architecture_contracts.py` | modify if needed | Extend checks only; never relax zero-exemption architecture, schema or docs gates. |
| `tests/test_db_foundations.py` | modify | Update latest-revision assertions and include the 0012-to-0011 round trip without weakening data preservation checks. |
| `tests/test_ticket_service.py` | modify | Preserve normalization/default-reason tests; update fake protocol and domain coverage. |
| `tests/test_ticket_repository.py` | create | Actual SQLite transitions, concurrent sessions, migration-compatible behavior. |
| `tests/test_ticket_migration.py` | create | Clean and populated upgrade with legacy conflicts; reporting continuity. |
| `tests/test_ticket_permissions.py` | create | Authorization, role changes and privacy, including cache misses. |
| `tests/test_ticket_operations.py` | create | Fault injection, panel/header idempotency, lifecycle and recovery. |
| `tests/test_ticket_transcript.py` | create | History, upload and verification cases. |
| `tests/test_ticket_views.py` | create | Persistent and stale controls, confirmation, modal and acknowledgment paths. |
| `tests/test_ticket_message_log_privacy.py` | create | Provisioning/active/closed/log destination exclusion. |
| `tests/test_control_ticket_contract.py` | create | Existing Control configuration, page save and snapshots. |
| `tests/test_auto_setup_blueprint.py` | modify | Keep explicit manually configured support role out of auto-provisioning. |
| `tests/test_control_stage3_reconciliation.py` | modify | Preserve transaction source check with outer guild lock. |
| `tests/test_setup_resource_key_schema.py` | modify if needed | Existing autocomplete/type boundary for support role. |
| `tests/test_cutover_read_only.py` | modify if needed | Ticket component/listener and worker maintenance regressions. |
| `docs/commands.md` | modify | Exact command and component behavior, role setup, repair and manual cleanup. |
| `README.md` | modify | Operational prerequisites and recovery notes. |
| `.superpowers/sdd/progress.md` | modify | Actual task verification ledger if using the repository's existing agent workflow. |

No website branch changes, Vercel settings, new dependencies, production service scripts, migration tool changes or separate dashboard work are in scope. If an existing contract test outside the table needs modification, stop and amend the file table with justification; do not weaken a regression to get green.

## 4. Verification loop (applies after every task)

Use Python 3.12 and the current local foundations harness. After each focused RED/GREEN task, run `.venv/bin/python scripts/verify.py` with the isolated environment's Python path including the workspace and src, an isolated DATABASE_URL, and no production secrets. The harness runs full pytest, timezone-sensitive pytest with TZ=Asia/Manila, Ruff lint/format, mypy, compileall, and clean temporary Alembic migration. All seven gates must pass. The prior manual commands below are supplementary; the newer harness is mandatory. Run the focused test first and record the expected red failure. Implement only the task. Rerun focused tests, then all gates below. Use a unique temporary database for each migration gate and never load production `.env` or tokens. The shell below assumes the repository root and an isolated environment with the existing dev dependencies installed.

```bash
# Install once in the isolated Python 3.12 environment.
python -m pip install -r requirements-dev.txt
# Run gates in a separate shell from the repository root.
set -eu
VERIFY_DB_DIR=$(mktemp -d)
trap 'rm -rf "$VERIFY_DB_DIR"' EXIT
export DATABASE_URL="sqlite+aiosqlite:///$VERIFY_DB_DIR/tests.db"
pytest
ruff check .
ruff format --check .
mypy src tests
python -m compileall -q src tests migrations main.py
DATABASE_URL="sqlite+aiosqlite:///$VERIFY_DB_DIR/clean.db" alembic upgrade head
DATABASE_URL="sqlite+aiosqlite:///$VERIFY_DB_DIR/clean.db" alembic current
```

Run dependency installation once before the baseline. All test/lint/type/compile/migration commands must exit zero; `alembic current` must show the expected head at that stage. The exit trap removes only the newly created temporary directory; capture gate output and exit status before discarding evidence. The exported `DATABASE_URL` isolates pytest; no test may read production data. The repository automatically applies migrations at startup, so do not start a mismatched-schema production database under a read-only flag as a substitute for a verified migration. For schema tasks additionally run the populated-upgrade tests. Run existing website contract tests only if needed for compatibility and use the actual repo-defined Node command after checking `package.json`; no website implementation. Exercise an isolated PostgreSQL instance for backend-specific locking/migrations if already available; otherwise record that portability is unverified and do not point the bot at Neon for testing. Record actual red and green results and updated task status. Never claim verification from the plan alone.

## 5. Increment 1: safe foundation

### Task 1.1: migration, types, reservations and lifecycle domain

**Files:** migration, models, ticket service/repository, service/repository/migration tests, analytics repository/service only if required to preserve current event semantics, existing analytics and Stage 5 regressions.

**Test first:** seed a database using actual migrations through `20261119_0011`, then upgrade with synthetic rows: enabled/disabled types, open, claimed, closed and deleted tickets, reopened tickets, duplicate active rows, prior events and unrelated feature rows. Assert IDs, counts, values, FKs, indexes, unique channel IDs and subsequent inserts survive. Test two independently connected async sessions opening concurrently, open vs reopen, two reopens, two claims, close vs reopen, old-slot release vs new reservation, repeated event handling and 25-to-26 type creation, including concurrent type updates. Verify rollback of reservation/event on failure. Test legacy duplicate groups retain all rows and block new openings/reopen for that member until resolved; closing one legacy row does not free the conflict slot while another remains. Test reporting excludes reservations/failures and manual deletion with no valid current closure; existing normal opened/closed counts are unchanged.

```bash
pytest -q tests/test_ticket_service.py tests/test_ticket_repository.py tests/test_ticket_migration.py
```

Expected red: the newer baseline lacks durable reservation, first-claim ownership, verified intent completion, export generation and type-cap invariants. Existing conditional close/reopen writes and event-based counts must remain green.

**Implement:** create new migration from exact expected head, using a proven, transactional migration for nullable channel ID. SQLite runtime AND migration connections enforce foreign_keys=ON; ordinary batch-recreation of the tickets parent would cascade-delete ticket_events. The only existing child FK is ticket_events.ticket_id -> tickets.id ON DELETE CASCADE. A migration test must explicitly enable foreign_keys, seed and compare all child rows, preserve all indexes/constraints and exercise interruption/rollback before any production consideration. Do not use a naive parent batch rebuild or silently disable FK enforcement. If a safe transactional rebuild cannot be proven, stop for a data-shape design amendment rather than using fake Discord channel IDs. Verify referencing event foreign keys survive the table alteration; run `PRAGMA foreign_key_check`, integrity check, and compare preserved row identities/counts in tests. Do not drop/recreate with data loss; do not weaken foreign keys or indexes. Seed one slot per existing active member, or a conflict sentinel for duplicates. Only authorized reconciliation through legitimate close/missing transitions resolves conflicts; no data deletion. Preserve existing closed/deleted values and events, do not fabricate transcript success. A legacy closed row has unknown/unverified export status and must be eligible for a real export if its channel exists. Preserve legacy subject absence rather than invent content. Keep existing ticket-type API and key normalization; validate the 25 enabled-type limit inside the shared serialized transaction, including re-enabling an old disabled type. Do not silently drop rows when legacy enabled count exceeds 25; allow disables to repair the state. Add the conditional transitions described in section 2. Preserve service interfaces temporarily where needed so the full codebase stays green; old write paths must be disabled or routed through safe domain operations before either increment is exercised on Discord.

Preserve the current event-based AnalyticsQueryService and SQLAlchemyAnalyticsRepository, schema_version: 2 payload, flat compatibility fields, distinct-closure counts, backlog, UTC windows, and median-duration semantics. Emit opened only for verified creation, closed only for verified closure, and the existing open/reopened event on verified reopening. Never emit a synthetic closed event for deletion. Preserve legacy audit values and migration 0009 backfilled events exactly. A provisioning/failed reservation does not count as opened; pending closure still counts as open until verified. No new automatic closure timestamp on missing channels. Test all existing reporting and Control fixtures without reducing coverage or adding metrics.

**Verify:** focused command above and full gates; clean + populated migrations, separate-session concurrency and legacy conflict reconciliation. Expected green, no duplicate slots, no lost events and no unrelated state changes. The migration is not applied to production.

### Task 1.2: privacy, resource readiness and global message-log exclusion

**Files:** resources, configuration cog/service, ticket permissions/service/repository, message logs cog, ticket permissions/log-privacy tests, setup-schema tests, read-only tests.

**Test first:** public category, unrelated role allow, `@everyone` role, missing support role, unsafe public/secondary log, staff role without Manage Channels, unrelated moderator, revoked support role, admin, opener who is staff, missing bot manage-role/history/attachment/mention permissions, uncached member, remapped/deleted role/log and legacy unsafe ACL. Ensure existing mappings can be repaired without broadening access automatically. Simulate edit/delete events arriving before channel ID is persisted: marker lookup must suppress forwarding; if unresolved skip content. Exclude registered active/closed/missing ticket channels, their thread children and all current/known historical ticket log destinations, even after a resource remap. Test that a general message-log destination mapped to a ticket channel or protected log cannot leak unrelated content. Make sure ordinary public message logs still work when positively classified. Test no ticket mutation under read-only, including configuration changed during an in-flight send; validate the bot-managed lock ordering and safe pending outcome.

```bash
pytest -q tests/test_ticket_permissions.py tests/test_ticket_message_log_privacy.py tests/test_setup_resource_key_schema.py tests/test_cutover_read_only.py
```

Expected red: inherited permissions, no support-role mapping, old staff predicate, missing durable ticket/history classification and unsafe log-destination collisions. Existing private/thread/category log exclusions must remain green.

**Implement:** one shared privacy/readiness policy per section 2.2. Extend the current hardened message-log eligibility check, including cache admission, edit/delete/bulk paths and destination check; do not replace its safe attachment cache, rendering or other exclusions. Preserve the passive telemetry default-deny filter and prohibit durable known ticket channels and historical destinations even after category/resource remaps. Check both current and retained historical mappings; use authoritative fetches for uncertain resources. During pre-adoption, log exclusions use known durable channel IDs and provisioning markers; classify thread parents as well as text channels, and exclude current and historical ticket-log channels and their threads. Reject a general-message-log destination that is itself a ticket channel, related thread or protected transcript log. If either source or destination cannot be safely classified, skip forwarding content; never assume a cache miss means a public channel. Do not add a privileged Members intent just to inspect cached members. Use typed ID overwrites where supported or explicit member fetch and verification. If a departed user's overwrite cannot be safely denied through the supported API, leave closure pending with repair guidance, not success. Keep `AUTO_SETUP_RESOURCES` discovery-first and do not add an automatically guessed support role. The existing `/setup role` path is the only new mapping mechanism. Revalidate after slash confirmation, not just at command entry. Ensure read-only also suppresses ticket deletion listener writes and old component mutations.

**Verify:** focused tests and full gates. Check emitted messages/log records for absence of raw subject, description, reason, attachments or transcript content outside authorized destinations. No Discord permission changes in production.

### Task 1.3: shared panel and header identity, durable recovery, compatibility

**Files:** ticket operations/cog/views/service/repository, runtime, control executor/cog/page-save executor/snapshot as needed, ticket operation/view/Control tests and existing runtime/Stage 5 regressions, docs/commands, README.

**Test first:** repeat `/ticket-panel post` concurrently; missing message versus Forbidden; moved panel; duplicate V1 panels; ambiguous Discord create/send response; restart between API success and DB commit; safe marker adoption; multiple marker matches; missing cached channel versus authoritative NotFound; duplicate deletion event; overlapping ready/resume callbacks; disable background tasks and read-only. Check existing Control type add/disable/feature changes, page-save rollback when the 26th type is added, existing payload fields and snapshot safety. Simulate a panel refresh request while an existing one is pending. Test old panel/control IDs cannot invoke unguarded actions. Confirm the Discord confirmation wrapper still works.

```bash
pytest -q tests/test_ticket_operations.py tests/test_ticket_views.py tests/test_control_ticket_contract.py tests/test_control_page_save_atomicity.py tests/test_control_page_save_worker_contract.py tests/test_control_plane_validation.py tests/test_control_foundation_regressions.py
```

Expected red: panel always sends, no durable reconciliation and duplicate Control implementation. The existing cache-miss fetch and NotFound handling are regression tests and must remain green.

**Implement:** use one operations coordinator shared by Discord and the existing supported Control refresh action. Persist canonical panel ID and pending marker; adopt existing V1 bot-authored panel only by explicit administrator choice. If multiple candidates exist or stored message absence is uncertain, block new publication and present IDs for repair without deleting messages. Edit canonical message in place and register persistent controls at startup; stale messages either resolve safely to the canonical panel or direct the user to it without creating a ticket. At this stage, keep safe old intake controls or temporarily display unavailable during the staged upgrade; no insecure V1 create/close path may remain active. If the full safe workflow is not implemented yet, keep intake/staff mutation controls explicitly disabled for this intermediate build. Do not ship an intermediate build to production.

Wire bounded recovery after ready/reconnect/resume and the manual repair entry point using BotRuntime injection and the existing lifecycle. Preserve the current injected callback IDs and the bot's shutdown order; no get_cog lookups or SQLAlchemy imports in cogs/views. Use confirmed channel deletion only, not cache miss. Use separate pending phases for external effects and shared operation serialization. Implement only recovery foundations and panel functions now; Task 2 adds concrete intake/close/export handlers. Register persistent IDs for old messages until safely retired. A repair operation checks current guild, bot authorship, permissions and expected intent, and reports conflicts without deleting channels. For a legacy panel or header without a V2 marker, require the administrator to supply its exact ID, verify the old bot-authored control/message and channel, and establish the new marker only after explicit adoption. Use the command surface in section 6; do not add general workflow tools.

Control: type/feature page saves remain DB-only. The existing page-save executor wraps these actions in a database transaction, and its executor already accepts explicit sessions and a prevalidated actor. Preserve that contract; verify no Discord calls happen during DB-only work. For ticket-specific DB-only paths, pass the actor already freshly checked during preflight into a shared DB-only mutation path; do not add network I/O inside the transaction, and do not bypass permission checks. Validate cap/config state inside the transaction; roll back the whole page save if a ticket change is invalid. Test a valid disable-and-enable batch at the cap. The local Control worker is always-on where configured, while hosted webhook mode remains supported; neither is changed. Preserve the shared runtime, prevalidated actor and explicit session contract. For a batch touching distinct ticket keys, process disables before additions if necessary while preserving result indices and atomicity; conflicting changes to the same key must be rejected or preserve their defined order. Do not weaken the cap or add a website feature. Return existing compatible fields and clear refresh instructions; use manual `/ticket-panel post` rather than a hidden send from type changes. Any existing supported refresh action is an external operation, outside the page-save transaction, and delegates to the same coordinator. Do not restore a website action removed from the current production web branch. The new support role is Discord-configured; do not expand website allowlists or payloads. Preserve existing snapshots and do not serialize pending form text, closure details, export contents or repair metadata. Validate resource/schema expectations for the extra role key; if compatibility requires a website change, stop and report instead of editing that branch.

**Verify:** focused tests + full gates. Smoke test safe panel rendering and authorized repair in a nonproduction guild if available, with intake/staff writes deliberately disabled until Task 2. Record remaining limitations of this intermediate increment. No production rollout.

## 6. Increment 2: essential ticket workflow

### Task 2.1: panel selection, intake and one private opening notification

**Files:** ticket cog/views/operations/permissions/service/repository, ticket operation/view/service/repository tests, docs/commands, README.

**Test first:** enabled type opens one required subject/description modal; direct response is prompt; a slow validation path uses an ephemeral Continue control, not defer-then-modal. Test whitespace-only/oversized text, unauthorized/guild-mismatched/stale controls, more than 25 legacy types, zero enabled types, disabled intake/type during form display and on submission, support role/log/category changes after validation, missing capacity, duplicate submit and concurrent open vs reopen. Test request acknowledgment before slow I/O. Verify one explicit-overwrite channel create request, stable reference and non-sensitive marker, bot-authored header with escaped subject/description and only permitted role mention. Simulate creation success before ID commit, failure before creation, ambiguous POST, deleted/unsafe channel, failed header, and failed/ambiguous notification; restart and reconcile without blindly creating or pinging again. No false `Created` response if the channel/header is not verified. Confirm other ordinary members cannot view the channel.

```bash
pytest -q tests/test_ticket_views.py tests/test_ticket_operations.py tests/test_ticket_permissions.py tests/test_ticket_service.py tests/test_ticket_repository.py tests/test_ticket_message_log_privacy.py
```

Expected red: V1 has no intake modal, late deferral, separate permission edit and unsafe create/retry behavior.

**Implement:** render current configured topics in canonical persistent selector; label <= 80, description <= 100 for Discord select (existing stored description remains <= 200), options <= 25. Use the type key as the value; no confidential information in component IDs or channel topic. On selection, respond with the modal immediately if the current panel/type can be validated within the interaction budget; otherwise defer/send a private Continue button bound to the actor, guild and short-lived selection, then open the modal in that new interaction. Revalidate all authoritative inputs on modal submit regardless. Modal subject 1–100, description 1–1,000 after trim; no optional form builder or extra fields. Acknowledge privately first; use the atomic slot and operation contract. Return an existing accessible ticket link or a pending reference without leaking information. Keep the payload durable only until header verified. Build private channel and header, allow the opener to send and attach files, notify the configured role once using explicit allowed mentions. Check actual notification capability; show an operational failure if role ping failed or cannot be verified. Never use usernames/subjects in channel names. Reuse header for subsequent updates. Complete each step using the recovery foundations; no repeating public panel buttons or duplicate greetings. If any action is blocked by configuration, explain privately how to contact staff without quoting sensitive values.

**Verify:** focused tests and full gates. Confirm the full opening path works using the nonproduction guild and a normal member, designated support-role member without moderation permissions, and unrelated member. Measure acknowledgment and creation latency after modal submission. Do not claim the platform can deliver a notification to an individual device: only the configured role mention is sent and verified where available.

### Task 2.2: claim, close, reopen and persistent staff controls

**Files:** ticket cog/views/operations/permissions/service/repository, ticket tests, docs/commands, README.

**Test first:** actor is unrelated member, old broad-permission moderator, configured staff, removed role, admin, opener claiming own ticket, duplicate or stale action, forged ticket ID/message, absent or mismatched channel, role revoked while modal open, changed configuration/read-only after confirmation. Race two claims, duplicate close, close versus reopen, open versus reopen and a retry after a lost response. Simulate failure before/after overwrite, uncached/departed opener, Administrator opener, role membership changes, failed header edit and confirmed deletion while work is pending. Assert a failed permission edit never frees the slot; successful close event and pending export committed together; reopening restores only allowed member access and clears assignee; previous closure history persists. No automatic deletion or new channel on reopen. Test legacy conflict resolution by closing individual conflicting active tickets with all history retained.

```bash
pytest -q tests/test_ticket_views.py tests/test_ticket_operations.py tests/test_ticket_permissions.py tests/test_ticket_repository.py tests/test_ticket_service.py
```

Expected red: V1 claims overwrite, stale state writes succeed, close/reopen can diverge from Discord access.

**Implement:** use shared state transitions, permission checks and coordinator. Render only meaningful controls for current state, with assignment and pending status in the header. Claim is not exclusive handling ownership. Collect close reason through modal (optional, max 1,000, default `Closed by staff.`); authorize at modal open and again at submit. Acknowledge before slow I/O, persist intent, set explicit deny using supported ID/authoritative member path, confirm effective result and final state. Do not claim administrator access was removed. Do not release slot on ambiguous failure. Persist closure and pending export in one transaction, then respond with truthful closure/export status. Do not fetch history before access restriction. Make the header recoverable independently of closure status. Reopening acquires slot before changing access; validate channel exists, opener is current member, no active competitor or unresolved conflicting operation, permissions safe and current role mapping reviewed; clear claim on verified reopen. If reopen permission change succeeds before commit, recover the same intent, not a new ticket. Use staff authorization for retry transcript, and administrator-only repair for broader ambiguity. Legacy controls call these same handlers or explicitly redirect. Use no channel rename on routine lifecycle changes.

**Verify:** focused tests and full gates. Exercise ordinary and privileged opener cases in the test guild. Keep mutation controls fail-closed until Task 2.3 implements transcript processing and the end-to-end close contract passes. Do not release any intermediate state.

### Task 2.3: complete transcripts, verified delivery and manual cleanup

**Files:** ticket transcript/operations/cog/views/service/repository, transcript/operation/log-privacy tests, docs/commands, README.

**Test first:** synthetic 0, 1, 500, 501 and larger histories; chronological order, multiline/Unicode, replies/embeds, no-text messages, attachments, missing required content/intent, partial history, permission errors, API upload size limits, a failed middle part, ambiguous send, crash after upload before commit, changed destination/ACL between parts, duplicate retry, successful retry after confirmed failure and retry after existing verified transcript. Verify capture boundary, exact part identities/count, all references and coverage status. No transcript text or attachment URLs in general logs/snapshot/DM; no silent truncation. Check source remains present after success and failure; include related-thread caveats in the cleanup guidance. Simulate close/mark-missing/reopen while export running. Check disabled background tasks/read-only suppress worker and preserve pending state. Test stale transcript after staff changes; prompt manual comparison and regeneration. Verify temporary files are cleaned and no attachment bytes are downloaded by the bot.

```bash
pytest -q tests/test_ticket_transcript.py tests/test_ticket_operations.py tests/test_ticket_message_log_privacy.py tests/test_ticket_views.py tests/test_control_ticket_contract.py
```

Expected red: V1 caps history at 500, flattens newlines, swallows upload failures and reports misleading success.

**Implement:** keep renderer and delivery independent and testable; use section 2.4. Export from a verified closed channel, with expected closure generation and captured boundary. If background execution is enabled, start one tracked in-process task after the user interaction response; the durable intent survives cancellation/restart. Bound concurrent exports and let Discord rate limits apply. If background work is disabled, state pending and require a later permitted explicit retry; do not promise automatic completion. When the result is known, update header with `Transcript pending`, `Transcript delivered` or `Transcript incomplete/failed`, and a safe reference. Distinguish export coverage from delivery; verified delivery alone is not proof all messages or attachment bytes survived. On ambiguous delivery check the restricted destination for matching bot-authored files; if recovery cannot prove completeness, keep a failed/incomplete state and require explicit repair. Staff can retry the current closure without reopening. Preserve prior export references and close history. Never automatically delete or archive channels outside the existing private logs. Document the manual cleanup steps prominently on successful closure/export and in the command manual, including the attachment-link limitation, compare-to-current-history requirement and rule to keep the source when preservation is incomplete.

**Verify:** focused tests and full gates. Controlled test guild smoke test: create a ticket, exchange test messages with a harmless attachment, claim, close, verify denial and the readable transcript, reopen, close again, verify both closure records and exports, manually preserve the attachment, manually delete the channel and confirm missing status. Repeat failure paths without exposing real data.

### Task 2.4: documentation, integration regressions and release candidate

**Files:** command manual, README, test files and only already-authorized implementation files for defects found in final verification.

**Test first:** trace every documented command/control to an actual handler and every acceptance scenario in the linked spec to a focused test. Run integration tests exercising old and new IDs after restart, config change through Discord/Control and the end-to-end smoke flow. Check no new website content, no unintended feature enablement and no extra dependencies. Check stale configuration and absence of role/log mapping fail safely.

```bash
pytest -q tests/test_ticket_service.py tests/test_ticket_repository.py tests/test_ticket_migration.py tests/test_ticket_permissions.py tests/test_ticket_operations.py tests/test_ticket_views.py tests/test_ticket_transcript.py tests/test_ticket_message_log_privacy.py tests/test_control_ticket_contract.py tests/test_cutover_read_only.py tests/test_setup_resource_key_schema.py
```

**Implement/finish:** reconcile all documentation with actual implemented behavior. Preserve the existing slash commands (`/ticket-type add|disable|list`, `/ticket-panel post`, `/setup role` and existing setup options) and confirmation wrapper. Add one narrow confirmed administrator repair command, proposed syntax `/ticket repair [action] [ticket] [message]`: action is one of `retry`, `adopt-panel`, `adopt-header`, `review-access`; `ticket` is required for ticket-specific actions, `message` for adoption, and omitted for role/log readiness review. Use decimal strings for Discord snowflake IDs (not slash-command integer parameters, which cannot represent all snowflakes). Parse and validate positive IDs and combinations, guild/channel/author/marker identity; no free-form raw data, no deletion, no force bypass of privacy/uniqueness. The command may retry known safe pending operations (including adoption of a uniquely verified channel marker or release of a definitively failed reservation), re-create an authoritatively missing header, adopt a uniquely validated known message, or verify readiness after staff manually resolve conflicts. Retry never releases a slot solely because an operator wants to proceed; it needs verified absence and a resolved prior request. If duplicate channels exist, staff inspect and preserve their contents, resolve duplicate effects manually in Discord, and retry only after the unique safe candidate is established. If it cannot prove a safe outcome, provide explicit operator instructions instead of forcing it. Require explicit operator choice to retire obsolete panel messages manually; do not add a delete action. Use the existing `/setup role key:ticket_support_role role:<role>` and `/setup feature feature:tickets enabled:<true|false>` to configure/pause intake. Recheck exact slash schema and allowed lengths on implementation; document invoker permissions, required/optional arguments, accepted normalization and failure conditions. Add no new member-facing slash workflow or support dashboard.

Document role configuration review and privacy caveats (all support staff, Discord administrators, alternative confidential contact), bot permissions including mention capability, Message Content intent, how to refresh the panel, how to retry/reopen, recovery references, transcript limitations, and manual channel deletion. Keep current Control compatibility: older website may describe old behavior until its independent documentation is updated; do not silently alter the website branch. Explicitly flag this discrepancy for the operator. No new UI/website work in this task.

**Verify:** focused tests and all repository gates. Run a small repeatable test-guild sample comparing old and new acknowledgment/creation times under comparable connectivity, include sample size and failures, and report P95 or a descriptive range if sample size makes percentile estimates unreliable. Targets: initial response under 500 ms P95 under normal conditions; creation under 3 seconds P95 when Discord permits. Discord interaction deadline is a correctness gate; the creation target is not permission to sacrifice privacy/recovery. No speedup claim without measured baseline. Verify no transcript worker blocks the interactive response or unrelated features. Keep rollback notes, migration verification and a manual smoke-test record with test role IDs redacted as appropriate. If live smoke tests or performance measurements are unavailable, do not report the release candidate as production-verified.

## 7. Final acceptance and independent review gate

Every row below is a release gate. Use actual evidence, not just a passing mock or prose claim.

| Spec requirement | Evidence / task |
| --- | --- |
| Explicit privacy, authorized staff role, safe logs, bot capability, native admin caveat | 1.2, 2.1, 2.2: structural ACL tests and test guild role matrix. |
| One active ticket per member, valid transitions, duplicate/concurrent operations and legacy conflicts | 1.1, 2.1, 2.2: real separate-session SQLite tests and populated migration. |
| Pause/stale type/panel/26th type/cross-guild and modal handling | 1.1, 1.3, 2.1: domain and Discord-facing tests. |
| Durable operations and verified adoption after interrupted Discord calls | 1.3, 2.1, 2.2, 2.3: fault injection after each effect before commit, multiple/uncertain results. |
| Complete history, verified delivery and attachment caveats | 2.3: 501+ message tests, multi-part failure/retry and manual test-guild cleanup. |
| Offline deletion, missing cache and maintenance | 1.3, 2.2, 2.3: reconnect, authoritative missing, Forbidden, old buttons and read-only tests. |
| Idempotent canonical panel and persistent controls | 1.3, 2.1: concurrent refresh and restart tests, operator adoption. |
| No general logging or Control content leak | 1.2, 1.3, 2.3: known/pending/retained channel, thread and protected destination exclusion, snapshot tests. |
| Compatibility, aggregate reporting, no out-of-scope feature | 1.1, 1.3, 2.4: existing suites, file diff, doc review. |
| Safe deployment, no data loss | 1.1, 2.4: clean/populated upgrades, backup restore and operator readiness. |
| Responsiveness | 2.1, 2.4: acknowledgment timing, test-guild baseline and V2 measurements. |

After an authorized implementation is complete, hand the spec, decision record, this plan, exact candidate commit/diff and test evidence to a reviewer who did not implement the code. Give the reviewer read-only access, not the implementation worktree. Require independent source inspection and, where available, isolated reproducible tests. Ask the reviewer to attack the privacy boundary, separate-session duplicate prevention, role changes, native permission bypass, ambiguous Discord operations, legacy migration conflicts, Control transaction boundary, partial export and restart/read-only paths. Check that the minimal scope remains intact. Findings must name severity, path/line, concrete reproduction and violated requirement; avoid style-only feedback. The implementing agent fixes blocking findings under the plan and reruns all gates. The independent reviewer rechecks fixes against the actual new candidate. Do not let the implementing agent certify their own changes as independently reviewed. Do not merge, push or deploy unless explicitly authorized.

## 8. Production handoff (not part of current planning authorization)

Only after owner approval of the plan, completed implementation, independent review, passing gates and explicit deployment authorization:

1. Confirm actual mappings, support role membership/privacy, historical logs, current tickets/duplicates and Message Content intent with the operator. Confirm a separate confidential staff contact exists. If privacy or configuration remains uncertain, pause intake; do not widen permissions.
2. Stop the local service using the documented authorized operator process; verify restricted database backup and restore on an isolated copy. Recheck exact migration head and candidate commit. Apply the verified additive migration only to the intended production DB; no automatic deploy or downgrade.
3. Restart only through the documented local macOS LaunchAgent operator process. Do not bypass relay restrictions or embed `launchctl` in other commands. Inspect safe startup/reconciliation results. Resolve legacy conflict groups, review historical ACLs and explicitly adopt the canonical panel. Leave intake paused until readiness passes. Do not create real test tickets to prove correctness without separate permission.
4. If failure occurs, pause intake and stop new background recovery as needed. Preserve all new records, pending markers and Discord objects. Do not restore an old database over later ticket changes or run a destructive downgrade. Prefer a forward correction. If rollback is essential, have an operator reconcile Discord-side effects against the backup and preserve post-upgrade records before selecting a compatible version. Do not assume code rollback alone is safe after a schema change.

This plan is approved for implementation, subject to the stop gates and independent review. It is not a report of executed tests or permission to commit, push, merge or deploy.

## 9. Local-baseline reconciliation (2026-12-06)

The actual deployment checkout is four unpushed commits ahead of GitHub. Relay 12024/12027/12028 confirmed the deployment database is at 20261119_0011 and the tracked local source at 26fbbbc212d4b86961e7687ec22faa215f458025. Relay 12034 fast-forwarded only the isolated feature worktree, retaining the draft documents and tests. Do not publish the four pre-existing local commits or modify production main as part of this task. Use migration 20261206_0012 (down_revision 20261119_0011).

Use the completed 2026-11-19 foundations critical path, its Stage 5 plan, 2026-11-19 foundations decisions, 2026-11-20 hardened-message-logs spec/plan and 2026-10-16 local-Control decision as additional authoritative constraints. Preserve existing injected callbacks, explicit Unit of Work, UTCDateTime, indexes, FK enforcement, event-based analytics, privacy-bounded telemetry, hardened message logging, confirmation permission rechecks, and shared BotRuntime. Read current local SUBAGENTS.md as well; its layered delegation is an owner policy, not permission to change providers or deploy. The draft tests from the old baseline require adaptation before the RED run. No new feature scope is approved. Independent review is still a separate release gate. Live role/log readiness, intent and test-guild measurements remain unverified.

Evidence: relay issues 12029-12033, 12036-12037. The first newer-baseline run (12035) found one subprocess package import failure in the isolated archive environment, not a diagnosed product defect; corrected isolated subprocess path rerun is 12038. Corrected pristine tracked-only baseline (12038): 678 passed, 1 skipped; timezone rerun 296 passed, 1 skipped; all seven verification gates passed. The isolated import-path error was resolved without source changes. PostgreSQL was not exercised. Draft V2 regression tests are excluded from this baseline and have not run; task-specific RED verification must follow. No production operation was performed.

### Task 1.1 verification

RED: 12042, five expected failures. GREEN: 12050, 684 passed and 1 skipped, 296 timezone tests passed and 1 skipped; all seven gates passed. Populated upgrade, interrupted migration rollback, legacy conflict and separate-connection concurrency tests passed. Existing Stage 6 revision assertions extended to include the new migration. PostgreSQL not exercised.

Compatibility verification: update the auto-setup blueprint assertion for the manual-only support role, and preserve the transactional page-save source assertion with the outer configuration lock.

### Task 1.2 verification

RED: 12052. Focused GREEN: 12054, 192 passed. Full-suite integration failures corrected in 12055; all seven gates passed in 12056 (exit 0, count output truncated).

### Task 1.3 verification

RED and focused GREEN: relay 12065 (4 panel tests). Shared runtime/Control/repair integration: 12066 (42 focused passed, full 704 passed/1 skipped, timezone 298/1 skipped, two mypy errors fixed in 12067). All seven gates passed in 12067. Intake and staff mutation controls intentionally disabled in this intermediate build. No live operations.

- Task 2.1: RED 12068; 12069 passed focused (29) and full pytest (708, 1 skipped), type check found keyword inference; corrected and all seven gates passed on this run.

- Task 2.2: RED 12073, three lifecycle/authorization regressions; focused GREEN and seven full gates on this run. V2 staff handlers and modal implemented but runtime registration remains disabled until transcript delivery is verified. Live Discord not exercised.

- Task 2.3: RED 12075; capture focused and mypy GREEN 12077; 12078 focused 28, full pytest 720 passed/1 skipped, timezone 298 passed/1 skipped. Corrected synthetic lost-response return type and verified all seven gates. No live guild or production operation.

- Task 2.4 file-table clarification: replace obsolete V1 ticket-specific stage5 regressions in tests/test_stage5_durability_migrations.py with V2 equivalents in tests/test_ticket_operations.py. The historical tests asserted unsafe orphan deletion, channel renames, and closing before permission confirmation. Retain callback-injection and all unrelated stage5 regressions. The V2 tests cover closure/export atomicity, access failures, departed/admin opener, competing slots, duplicate closure, verified retry and retained channels.

- Task 2.4 implementation: relay 12080, 106 focused passed, 710 full passed/1 skipped, 282 timezone passed/1 skipped; all seven gates and diff whitespace check passed. Final author review corrected outdated command documentation, fresh administrator-role verification, sanitized unexpected ticket error logs and final transcript read-back. Final verification: ================== 711 passed, 1 skipped, 1 warning in 22.06s ==================, ================== 282 passed, 1 skipped, 1 warning in 15.11s ==================; all seven gates passed.
- Independent review BLOCKED: authorized Codex runner 12058 exhausted workspace credits. Authorized Antigravity worker 12064 could not read the scoped worktree in headless mode. No independent approval claimed. Real Discord test guild and optional PostgreSQL parity are not verified. Release acceptance remains blocked; no commit, push, deployment, production database access or live ticket mutation. Work remains in the isolated local worktree.

### Self-review remediation

Owner authorized fixes to the six defects reproduced in relay 12085/12086. RED: 12089, six expected failures. Use existing plan file table, no schema change or additional feature scope. Explicit release-creation is a narrow repair for an unattached reservation only: administrator inspection plus a fresh complete guild channel listing that matches neither marker nor name; no deletion or unconditional release. Separate staff-role readiness from intake and export prerequisites. Keep truncated/conflicting transcript searches ambiguous; persist header-refresh intent with export state.

Self-review remediation GREEN: relay 12091. All 47 focused ticket tests passed, including the six RED regressions. Full pytest: 717 passed, 1 skipped; timezone pytest: 282 passed, 1 skipped. All seven verification gates passed (pytest, timezone pytest, Ruff lint and format, mypy, compilation, clean SQLite migration). No runtime changes after that verification. The narrow administrator release requires human inspection and an authoritative channel listing, and is not automatic cancellation or deletion. Independent review and live test-guild acceptance remain unverified; optional PostgreSQL test remains skipped. No commit, push or deployment authorized or performed.

### Final bounded safety remediation (owner approved)

Independent audit 12094 identified seven high-severity paths plus smaller permission/authorization findings. Owner directed only necessary realistic fixes. One task: fresh ACL readback immediately before posting intake and before opening, sanitized repair errors, no release of an uncertain channel request, incomplete coverage for forwarded snapshots, create-overwrite permission preflight, timeout-compatible closure, fresh Control membership, bounded pending-export selection, and explicit administrator retry of a missing publication after inspection. No new schema or background system. For role/log replacement mid-operation, finish pending work before changes; restore old mapping/access if possible, otherwise preserve source and handle manually with the owner. No automatic transfer, unsafe cancellation, deletion or data repair. Record meaningful RED, focused GREEN, seven gates; one targeted independent verification only, then live test-guild acceptance before deployment.

File-table clarification for final safety remediation: add tests/test_control_community_backend_integration.py, tests/test_control_community_r2.py and tests/test_control_utilities_r2.py for REST membership mock compatibility only. Relay 12100: all 60 focused tests passed; eight full-suite failures were old SimpleNamespace fixtures missing fetch_member. Preserve all behavioral assertions.

Bounded safety remediation: RED 12098 (ten expected regressions), 12099 (pending-export selection regression); focused 12100 (60 passed), Control compatibility 12101 (20 passed). Final verification on this relay run: ================== 728 passed, 1 skipped, 1 warning in 22.74s ==================, ================== 283 passed, 1 skipped, 1 warning in 15.35s ==================; all seven gates passed. Scope frozen. The rare simultaneous role/log replacement plus unfinished operation cases remain documented manual maintenance, not automated recovery. Live Discord and PostgreSQL parity remain unverified. No commit, push or deployment.

Final bounded independent review PASS: relay 12103. Codex GPT-6.2 Sol high verified all eight agreed safety checks and focused tests against a read-only 283-file manifest. The reviewer matched all file checksums and did not run tests. No new code findings within the frozen scope. Manual reconciliation for uncertain channel creation and resource replacement remains accepted. Final release gate is live acceptance in a separate authorized Discord test guild; PostgreSQL parity remains unverified. No further broad audit or feature work is required before that acceptance. Nothing committed, pushed or deployed.

Deployment preparation (owner requested live rollout): production read-only preflight 12109 matched the reviewed base and SQLite revision 20261119_0011; no active tickets; integrity OK. Relay 12112 validated local hosting and rehearsed an online SQLite backup, restore, and migration to 20261206_0012 on a disposable private copy. All 30 existing tables and original-column row digests matched; three tables added, two tickets and seven ticket events preserved. Release content matches the independent 12103 manifest except appended documentation. Prepare one local feature-branch release commit; do not publish pre-existing local commits, merge own work, alter live source/database while running, or circumvent the manual launchctl boundary. Separate authorized Discord test-guild acceptance remains pending. After acceptance, the operator stops the service, preserves the dirty local SUBAGENTS.md, backs up the stopped database to restricted storage outside Git, fast-forwards local main to the accepted release commit, runs checks and migration, then bootstraps and verifies the bot. Configure the dedicated support role, review access, refresh the existing panel, and verify legacy header adoption as needed. Preserve source channels and avoid any destructive downgrade. No live deployment performed.

### Live acceptance follow-up: compact panel footer

Owner requested a shorter visible recovery reference during live acceptance. Keep the same durable marker and existing canonical message. Render the complete hexadecimal marker as URL-safe base64 without padding, under the panel-specific `Panel: ` prefix (22 characters for the UUID plus prefix); preserve the old footer as a recognized format. Do not shorten the underlying identifier, alter stored state, weaken authorship/duplicate checks, or change headers/transcripts. Test compact publication, in-place refresh from legacy format, interrupted publication and mixed-format duplicates, and detection of unadopted compact panels even without controls. Then run the seven existing gates. Only the panel operation, its tests and this plan/decision change. Prepare a local release commit; operator stops/restarts the existing LaunchAgent for local promotion. No database migration or website changes.

Compact panel footer RED 12140: four expected failures. GREEN and all seven verification gates passed on this run. No schema or durable state changes. Old markers remain supported.
