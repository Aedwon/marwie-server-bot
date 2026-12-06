# Rob-bot Ticket System V2: Minimal reliability and usability overhaul

Date: 2026-12-06
Status: Revised after owner-approved scope reduction. Approved for implementation by owner in this conversation; no deployment authorized.
Repository: `Aedwon/marwie-server-bot`
Intended location: `docs/superpowers/specs/2026-12-06-ticket-system-v2.md`
Audited bot baseline: local `main` at `26fbbbc212d4b86961e7687ec22faa215f458025` (four commits ahead of remote `c6ad745548597c189ad9fe8bf1f75f451a40c9b0`); migration head `20261119_0011`.
Audited website baseline: `web/rob-bot-site-production` at `7d55392cf5a2808d3456b561191f5f08d9a62dbb`

## 1. Goal and scope

The server has approximately 1,800 members and receives about one ticket per month, according to the owner. Design for approximately 12 tickets per year, not a high-volume helpdesk. Make the existing Discord workflow reliable, private, and easy to use. Correctness matters more than throughput.

### Required behavior

- One reusable ticket panel with configurable ticket types and a simple intake form.
- One active ticket per member per server, enforced in durable storage.
- Private text channels with explicit permissions and a designated support role.
- Notify support staff when a ticket opens.
- Staff can claim, close, and reopen tickets.
- Complete retrievable message history in a readable transcript; verify delivery to the existing restricted ticket log. Retain closed channels until staff manually verify the transcript and preserve necessary attachments before deleting.
- Persistent controls, restart recovery, prompt Discord interaction responses, and actionable failure messages.

### Explicit exclusions

Do not build a ticket queue, dashboard, website enhancements, priority levels, advanced routing, transfers, participant management, escalation, reminders, inactivity closure, automatic channel deletion, rating system, new analytics, reply templates, FAQ, private notes, test mode, member-facing history or transcript portal, configurable form builder, dedicated archive store, automated attachment backup, retention scheduler, caching layer, Redis, new hosted database, or AI assistance. Keep the existing event-based analytics and Control configuration/export compatibility; do not expand them. There is no automatic retention period or reopening deadline. No channel or history is automatically deleted or purged by the ticket feature.

Keep the current Python/discord.py, SQLAlchemy/Alembic, and local SQLite deployment. No additional recurring infrastructure cost. Use existing resource configuration and maintain the separation between the bot and website production branches.

## 2. Why these changes are necessary

The original static audit found these issues in the existing implementation. They remain relevant at low ticket volume.

| Finding | Required correction |
| --- | --- |
| Creation inherits category permissions; granting the opener access is a second API call. A broad category can expose tickets. | Explicit private overwrites in the create request. |
| Auto-provisioned private categories do not grant non-admin support staff explicit access. The existing staff permission check does not ensure visibility. | Designated support role and matching action authorization. |
| The active-ticket check is separate from creation; simultaneous submissions can create duplicates. Reopening also bypasses the limit. | Atomic reservation shared by create and reopen. |
| Claims overwrite previous claims; state updates do not enforce valid transitions. | Conditional state changes and idempotent actions. |
| Channel creation, database writes and message delivery can fail independently. | Recoverable durable intent and startup reconciliation. |
| Closure fetches history before restricting access, skips uncached members, and can report transcript delivery when none occurred. | Verified access change, independent transcript result, ID-based permission handling. |
| Transcripts fetch only the oldest 500 messages and store attachment URLs that can expire. | Complete paginated retrievable history and clear attachment limitations. |
| Ticket edits/deletions can be mirrored into general message logs. | Exclude ticket content from generic message logs. |
| A missing cached channel is treated as deleted. Offline channel deletion is not proactively reconciled. | Authoritative verification, including after restart. |
| A stale selector can bypass paused intake; existing components lack an explicit maintenance guard. | Recheck current state and maintenance policy at every mutation. |
| Refreshing a panel posts duplicates; more than 25 types are silently truncated. | Canonical message ID, validated type count, no silent omission. |
| Current tests cover only three basic service cases with fake persistence. | Focused permission, persistence, recovery and integration tests. |

These were findings against the original remote baseline. Local re-audit at 26fbbbc preserves the approved product scope but qualifies the findings: per-member in-process create/reopen locks, authoritative fetch on cache miss, conditional open/close/reopen writes, injected persistent callbacks, opener member-fetch fallback, orphan cleanup, and honest transcript-send failure reporting already exist. Message logging already excludes private/category/thread sources and mapped sensitive resources; passive telemetry already excludes sensitive categories/channels by default. Analytics already counts ticket lifecycle events with historical backfill. These are partial or completed fixes to preserve, not new work. Remaining gaps: inherited ACLs and broad staff authorization; duplicate prevention not durable across failures/sessions; claims still overwrite; closure/reopen write state before verifying Discord permissions; missing durable intents and export IDs; limited history; unsafe/unknown destination and remap edge cases; stale intake/read-only components; duplicate panels; no intake modal/notification; no restart reconciliation. General logging still needs durable registered-ticket/history/marker checks and destination collision protection beyond current ACL/category checks. Do not change existing analytics behavior or add new metrics; only ensure new transitions emit authoritative opened/closed/reopened events. Local database metadata: one closed and one deleted ticket, zero duplicate active-member groups, one enabled type, existing panel/category/log mappings, migration 0011. No production ticket content was read. Actual Discord permissions, intent and performance remain unverified.

## 3. Member and staff experience

### 3.1 Panel and intake

Maintain one canonical ticket panel in the configured ticket-panel channel. Show a short privacy notice (visible to designated support staff and administrators), a brief instruction, and a type selector. The selector opens a modal directly when practical. Require a subject (1–100 characters) and a description (1–1,000 characters); reject blank or whitespace-only required fields. Members can attach files after creation in the private channel. Do not request credentials or secrets. Escape untrusted text and disable uncontrolled mentions.

Keep existing type keys, labels and descriptions. Each type describes a topic only; all types share the same support role and configured channel category. Support at most 25 enabled types in a single selector. Reject a configuration that would exceed the limit, with a clear reason. If legacy data already exceeds it, block publishing the new selector and ask an administrator to disable excess types; do not discard existing types. With no enabled types or paused intake, display an unavailable state.

Revalidate guild, member, type, current feature enablement and maintenance state at modal submission. Old panel buttons and open forms cannot bypass paused intake or disabled types. Modal selection must receive its initial response promptly; if validation cannot finish in time, use a short-lived private Continue control instead of sending a modal after deferring that same interaction. No cache layer is required.

On submission, acknowledge privately before slow database or Discord operations. If the member already has an active ticket, return its link only after confirming access, or a pending ticket reference if creation or channel availability remains uncertain. Otherwise, create a private channel named `ticket-<id>` using the reserved ticket reference. The header shows the ticket number, type, subject, description, opener, and current assignment. Provide Claim, Close and, for closed tickets, Reopen controls. Return the channel link when creation is verified. Do not report an incomplete operation as successful.

### 3.2 Staff actions

A configured support role is the common operational role for all tickets. Staff can work directly from the new-ticket notification and the existing ticket channels. Administrators can configure the system and handle tickets. No queue or staff dashboard is necessary at this volume.

- **Claim:** Any eligible staff member other than the opener may claim an unclaimed open ticket. A second claim returns the existing assignee, without replacing them. A claim is informational ownership, not exclusive permission to reply or close. Other authorized staff can handle the ticket if necessary. Display the assignee on the existing header. No transfer or assignment-management workflow.
- **Close:** Any authorized staff member can close an active ticket. Collect a short reason (maximum 1,000 characters; default `Closed by staff.`). Restrict opener access and verify the restriction before reporting closure. Show whether transcript delivery is pending, verified or failed. Keep the channel for staff review. Never delete the channel during close.
- **Reopen:** Staff may reopen a closed ticket while its channel still exists, provided the opener is a current guild member and has no other active ticket. Restore the opener's access, clear the current assignee and preserve all prior closure records. Do not allow reopen while a conflicting close or transcript operation is running. If the old channel was deleted, the member must open a new ticket. No automatic expiry or member-facing reopening mechanism is required.

Use the existing header for status updates; avoid unnecessary channel renames, new messages and repeated role pings. Provide a private, actionable error if a control is invalid, unauthorized, already completed or blocked. If the header becomes unavailable, provide an administrator recovery path to restore it.

## 4. Privacy and permissions

### 4.1 Configuration and access

Use the existing configured ticket panel channel, ticket category, and ticket logs channel. Add one configurable support role. All ticket types share this role. Administrators must select a trusted role suitable for viewing all ticket topics. A member who needs to report an issue privately from that role must use another existing confidential staff contact; restricted per-type routing is outside this specification.

Construct the entire channel overwrite set at creation, independent of inherited category permissions:

- Deny the default role (`@everyone`) channel visibility.
- Grant the opener view, send, and read-history permissions.
- Grant the configured support role view, send, and read-history permissions.
- Grant the bot all permissions needed for its ticket operations.
- Do not inherit unrelated category role or member grants. Do not enable permission synchronization that would replace the explicit private policy.

Discord server owners and users with Administrator can bypass channel restrictions. Do not promise privacy from them. Staff action authorization requires the currently configured support role or Administrator, not merely Manage Channels or Moderate Members. Recheck current authorization, ticket guild/channel identity, state, and actual bot capability before each mutation, including modal submissions and recovery commands. Never rely on visibility of a button for authorization.

Verify the configured category, role and log destination are valid, belong to the guild, and have suitable permissions. The ticket log must be accessible only to the designated support role, authorized administrators and required bot access; it must not be the public panel or general message-log channel. If safe configuration is missing, stop new intake and tell administrators what to fix. Existing tickets must remain recoverable. Check effective access rather than trusting channel names or the default-role denial alone. If an existing ticket has unsafe permissions, alert administrators and do not disclose content until repaired. Do not silently broaden legacy ticket access during migration.

Changing the support role is an administrative operation. While existing ticket channels or transcript logs still grant access to the previous role, block new intake until an administrator reviews and reconciles those access rules. Do not automatically expose old conversations to a newly selected role. Administrators retain responsibility for Discord role membership and native permission changes.

### 4.2 Content handling

Automatically exclude known ticket channels from ordinary message edit/delete logs, including channels in pending provisioning and retained closed tickets. Resolve ticket identity using durable records and, during an uncertain creation, a recognized reservation marker. When ticket identity cannot be determined safely, skip forwarding content instead of risking disclosure. Log only non-sensitive operational identifiers and failure references in general bot logs. Do not send transcripts or sensitive details by DM or through Control snapshots. Mention only the intended support role for the opening notification; never parse member-provided mentions. Keep notification text neutral and inside the private ticket channel.

On close, explicitly deny the opener's view and send permissions, including when the opener is uncached. Use supported ID-based overwrites or authoritative membership resolution. The opener's member-specific denial takes precedence over ordinary role grants, but Discord administrators and the server owner can bypass it. Disclose this limitation and do not report that privileged openers have lost access when they have not. Reopen must never restore unrelated permissions or implicitly grant a nonmember access.

## 5. Lifecycle and recovery contract

Use a small durable lifecycle: provisioning, open, closed, and missing/deleted. Claim is an optional assignee on an open ticket (the existing `claimed` status may be retained for compatibility). A pending closure or reopen must have a durable intent and block competing mutations until verified. A separate transcript status records pending, verified or failed delivery for each closure. Avoid a general workflow engine.

### 5.1 Atomic operations

- A ticket in provisioning, open/claimed, or a pending close/reopen reservation consumes the member's single active slot. Release the slot only after verified closure or confirmed absence. Reserve the slot atomically before calling Discord, using database constraints or an equivalent durable unique reservation, not only an application-level check. Use the same rule for reopening.
- Commit accepted state transitions and their audit events together. Guard each write by expected state/assignment or a version check. Retried or competing interactions must not repeat an already accepted action. No database transaction may span a Discord network request.
- Preserve existing stable ticket IDs, guild IDs, channel IDs, type, opener, creation time, current assignee and closure information. Preserve the event history. Record each successful close and reopen separately so a second closure does not erase the first transcript or its outcome.

### 5.2 Creation and recovery

Reserve a durable ticket reference before creating the channel. Include a stable, non-sensitive ticket marker in the channel topic. Create the channel with all overwrites in one request. Store the returned channel ID, verify its privacy and usability, and publish the canonical header. A failed header or notification leaves a recoverable ticket, not permission to create a duplicate. Notify the support role once after creation; if delivery fails, record the failure and expose an administrator retry. Do not duplicate a notification whose outcome is uncertain without checking the existing header or alert first.

On startup/reconnect, reconcile unfinished creation, closure, reopen and transcript operations, and missing registered channels. If a channel-create request succeeded before its result was stored, adopt a uniquely matching safe channel using the durable marker. If absence is authoritatively established and the prior request cannot still complete, release or retry the reservation. If the outcome is ambiguous or multiple matches exist, retain the reservation, alert the operator, and require explicit repair. Never create another channel blindly or delete a potentially valid channel to resolve uncertainty.

A missing cached channel, inaccessible guild, Forbidden response or transient error is not evidence of deletion. Only authoritative absence confirms a missing channel. Mark manually deleted tickets as missing/deleted, not successful resolutions; retain records and transcript references. Never recreate a deleted conversation as though its history remained intact.

Use a bounded startup reconciliation and on-demand retries. An interrupted transcript must be recoverable after restart. No continuous helpdesk scheduler or high-frequency polling. Log blocked operations and provide a narrow, administrator-only retry/repair action keyed by ticket reference, with confirmation for any mutation. Do not implement a dashboard. Respect the repository's maintenance/read-only and background-task settings at every entry point, including old buttons, modals, Control actions, listeners and recovery work. Resume pending work only when permitted.

## 6. Transcript and manual cleanup

Closure and transcript delivery are separate outcomes. After a close request, restrict ordinary opener access, verify the result, and persist the close event. Promptly acknowledge the action; generate and deliver the transcript outside the interactive critical path. A failed transcript does not undo a verified closure, and must not be reported as delivered. Keep the channel and offer staff a Retry transcript action.

Read all retrievable channel history in bounded pages, not only the earliest 500 messages. Preserve chronological order, timestamps, author identifiers, message IDs, line breaks, available text, relevant embed/reply information, and attachment filenames, IDs and links. Use a readable UTF-8 text transcript, splitting large exports into numbered parts if necessary to fit Discord upload limits. Include ticket reference, closure event, and message count. Do not introduce HTML rendering, a separate archive service, or permanent local transcript storage. Verify that the complete set of transcript files was delivered to the configured restricted ticket log; persist the log message/file references and delivery result. If delivery is ambiguous, inspect existing messages before retrying to avoid duplicates.

A complete transcript means the retrievable history at the time of capture, not messages already deleted or content Discord did not make available. Verify the Message Content intent is configured for the required coverage. If history retrieval is incomplete, message text or required metadata is unavailable, or any transcript part fails delivery, mark coverage or delivery incomplete. Do not claim full preservation. Discord attachment URLs can expire. A text transcript containing attachment links does not preserve attachment bytes. Clearly identify attachments that require manual preservation and instruct staff to download or otherwise preserve necessary files in an approved restricted location before deleting the source channel.

Manual cleanup is the only cleanup policy:

1. Staff confirm the ticket is closed and its transcript has been delivered and is readable in the restricted log.
2. Staff compare the current conversation with the export. If messages changed or were added after capture, regenerate and verify the transcript before deletion. Preserve necessary attachments and verify access to the preserved copies.
3. If any required content is missing, keep the channel. Staff may delete a channel through Discord only after completing these checks. The bot offers no Delete button or automatic deletion operation.

This is an operational safeguard, not a technical guarantee against manual Discord deletion by privileged users. Discord permissions and the server's operating procedure must enforce it. No automatic retention expiry or backup system is added; the owner remains responsible for retention of closed channels, logs, attachments and backups. Do not silently assume old closed channels have verified transcripts.

## 7. Panel, commands and compatibility

Preserve `/ticket-type add`, `/ticket-type disable`, `/ticket-type list`, `/ticket-panel post`, existing setup commands and existing slash-command confirmation policy. Add only the support-role mapping and narrow administrator repair/retry capability needed by this design. Existing staff actions remain Discord components. Configuration changes that affect the public selector must refresh the canonical panel or clearly tell administrators to refresh it; stale controls revalidate before creating tickets. Paginate or bound type-list output where needed to fit Discord limits.

Persist the canonical panel channel/message identity per guild. Posting again edits the same message. If the stored message is authoritatively absent, create a replacement and record its ID. If the panel moves or multiple V1 panels exist, require explicit administrator adoption or retirement; never blindly repost after an ambiguous API result. Existing persistent button IDs must keep working safely through migration or give an explicit instruction to use the replacement panel. Register persistent views at startup; reconstruct state from durable records and validate the triggering message/channel. Do not register ephemeral intake forms as durable sessions.

Keep the existing Control type/feature configuration interfaces compatible. Existing Control actions must use the same validation and shared panel behavior as Discord commands; no separate website work, new snapshot fields for content, or new Control connection. If the website is disconnected from the local Mac deployment, Discord remains fully functional. Do not change website deployment configuration or merge production branches.

Keep existing aggregate reporting working. Do not add metrics, dashboards or ratings. Update the canonical command manual and relevant setup instructions to match actual behavior, including support permissions, privacy limitations, transcript coverage and manual cleanup.

## 8. Migration and rollout

Before implementation, re-read repository instructions, the existing V1 spec/plan and applicable decisions. Confirm current migration head, actual database, live resource mappings, support role, log privacy, privileged intent settings, existing active/closed tickets and old panels. Use counts and configuration metadata; do not inspect private ticket content for routine readiness. Back up the current SQLite database and verify restore before changing its schema.

Use an additive Alembic migration. Preserve existing ticket records, event rows, channel IDs, type keys and existing claims. Reconcile stale claims against current staff eligibility. Map legacy closed/deleted rows to closed/missing history without inventing successful transcript delivery. If existing duplicates violate the one-ticket limit, retain them, block new reservations for affected members and require staff reconciliation before applying the normal uniqueness invariant. Do not silently merge, delete or close a legacy ticket. Require explicit configuration review before widening access to existing channels. Keep old controls safe while the new panel is adopted. No old-bot data import.

Implement in two increments: (1) permissions, durable state, panel idempotency and recovery; (2) intake form, staff controls, notifications and reliable transcripts. Verify both in a nonproduction guild before rollout. Keep the existing deployment process; no automatic push, restart or deployment. If rollback is needed, pause intake and recovery work first and preserve new state and Discord-side effects. Do not destroy data to downgrade.

## 9. Acceptance and verification

The implementation plan must use test-first development and the repository's current verification gates. Test concurrency using a real SQLite database with separate sessions; fake repositories alone cannot prove atomicity. Preserve PostgreSQL-compatible semantics without adding a new production database. Test any backend-specific migration/constraint behavior before claiming portability.

| Scenario | Required result |
| --- | --- |
| Public category, missing role, unsafe log or insufficient bot permissions | Private creation only, or fail safely before exposing content. |
| Two concurrent opens, repeated submit, open versus reopen | At most one active reservation per guild/member; return the existing or pending ticket. |
| Paused intake, disabled type, 26th enabled type, stale or cross-guild interaction | Reject safely; no silent omission or unauthorized channel creation. |
| Concurrent claims, repeated close, close versus reopen | One valid transition wins; no overwritten claim or conflicting external operation. |
| Unauthorized member, revoked staff role, uncached opener, departed opener | Current access checks enforced; no cache-based false success or unauthorized reopen. |
| Crash/timeout during creation, header delivery or notification | Resume or adopt safely; no blind duplicate creation or alert. |
| Close permission failure, missing log, failed upload or interrupted history read | Accurate pending/failed status; retain source channel; retry safely. |
| 0, 501 and larger message histories, multiline text, attachments, partial content, upload limit | Complete retrievable history in order; clear coverage, attachment and delivery status; no silent truncation. |
| Reopen after prior close, conflicting active ticket, missing channel | Preserve past events and exports; restore access only when eligible; do not recreate deleted history. |
| Offline deletion, cache miss, Forbidden, reconnect | Confirm absence before marking missing; retain history. |
| Panel repeated refresh, moved/deleted message, old controls, ambiguous send | Edit canonical message or recover safely; no unbounded duplicate panels. |
| Message-log edits/deletes during provisioning, active and closed phases | No ticket content appears in general logs or shared snapshots. |
| Read-only mode, restart during pending work, populated schema upgrade | No prohibited mutations; pending operations recover; existing data preserved. |
| Controlled Discord smoke test | Open, claim, close, verify transcript, reopen, close again and manually clean up using designated test roles. |

Performance acceptance: acknowledge interactions within Discord's deadline; target P95 under 500 ms for the initial acknowledgment under normal connectivity, and under three seconds for creation when Discord API conditions permit. Measure a small repeatable baseline and V2 sample; disclose actual latency and platform throttling. No 100x speed claim or load-testing infrastructure. Use one channel-create request with explicit overwrites, avoid unnecessary network and database calls, and do not block user responses on history export. Correctness takes precedence over latency.

Run the current CI gates, including pytest, Ruff lint/format, mypy, compileall, clean Alembic upgrade and populated upgrade verification. Verify the existing Control contract where shared behavior changes. Release only after critical privacy, duplicate-prevention, transcript-delivery and recovery scenarios pass and an operator confirms live mappings, log privacy and the manual deletion procedure. These are planned checks, not reported test results.

## 10. Decisions and source record

The owner approved reducing the larger V2 design to the essentials at the reported ticket volume. The revised design assumes one shared support role across all topics, staff-only reopening, no automated retention, and manual preservation of necessary attachments in existing restricted storage. Confirm the actual role and destinations at implementation preflight. If the community needs confidential routing between staff teams, revisit the shared-role decision before implementation; do not build that feature speculatively.

The earlier audit and re-review used the following sources. The original bot is a behavior reference only; do not port its direct SQL, name-based uniqueness, unchecked mutations, rating/reminder system or automatic deletion.

- [Repository instructions](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/AGENTS.md), [design instructions](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/CLAUDE.md), [V1 specification](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/docs/superpowers/specs/2026-08-22-complete-bot-v1.md), [local hosting decision](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/docs/superpowers/decisions/2026-10-16-local-macos-hosting.md).
- [Ticket implementation](https://github.com/Aedwon/marwie-server-bot/tree/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/src/marwie_bot/features/tickets), [database models](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/src/marwie_bot/db/models.py#L88-L130), [existing tests](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/tests/test_ticket_service.py).
- [Configuration provisioning](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/src/marwie_bot/features/configuration/provisioning.py), [message logs](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/src/marwie_bot/features/message_logs/cog.py), [startup and intents](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/src/marwie_bot/bot.py), [Control executor](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/src/marwie_bot/features/control_plane/executor.py), [command manual](https://github.com/Aedwon/marwie-server-bot/blob/c6ad745548597c189ad9fe8bf1f75f451a40c9b0/docs/commands.md#L518-L610).
- [Website ticket configuration](https://github.com/Aedwon/marwie-server-bot/blob/7d55392cf5a2808d3456b561191f5f08d9a62dbb/docs-site/control-utilities.js), [original bot ticket implementation](https://github.com/Aedwon/Discord-Bot/blob/main/cogs/ticket_cog.py).
- Discord documentation: [interaction responses](https://docs.discord.com/developers/interactions/receiving-and-responding), [components](https://docs.discord.com/developers/components/reference), [permissions](https://docs.discord.com/developers/topics/permissions), [privileged intents](https://support-dev.discord.com/hc/en-us/articles/6207308062871-What-are-Privileged-Intents), [channel/server limits](https://support.discord.com/hc/en-us/articles/33694251638295-Discord-Account-Caps-Server-Caps-and-More). Platform constraints were reviewed during the original audit; recheck applicable API limits when implementing.

No implementation, repository commit, deployment, live-server inspection or test execution occurred during this specification revision.
