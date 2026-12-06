# Ticket System V2 decisions

Date: 2026-12-06
Status: owner-approved scope reduction and implementation
Intended location: `docs/superpowers/decisions/2026-12-06-ticket-system-v2.md`
Spec: `docs/superpowers/specs/2026-12-06-ticket-system-v2.md`

## Keep the system proportionate to the actual demand

The owner reported approximately 1,800 members and one ticket per month. The owner approved cutting the comprehensive V2 proposal to essential functionality. Keep private Discord channels, basic intake, claim/close/reopen, staff notifications, transcripts, durable duplicate prevention, recovery and panel updates. Drop advanced routing, queues, analytics expansion, ratings, reminders, automatic closure/deletion, participant management, templates, FAQ, website enhancements and caching. This supersedes the earlier uncommitted comprehensive V2 proposal, not unrelated V1 features.

Cost: administrators handle the small workload manually. The bot still needs durable guards around operations that can fail between Discord and the database.

## One support role and one active ticket

Use a single designated support role for all topics and permit Administrator access. Keep one active ticket per member per guild, including unfinished provisioning and reopening. These are the defaults in the approved revised spec. They replace the V1 ticket authorization rule based on Manage Channels or Moderate Members. The support role requires explicit operator configuration; never infer it from role names or grant access to existing conversations automatically.

Cost: all support-role members can see all topics. Sensitive complaints against the support team need an existing alternative confidential contact. Concurrent unrelated requests from one member must be handled in the same active ticket or after closure.

## Keep local hosting and manual cleanup

Retain the current SQLite/macOS deployment and the existing Control compatibility boundary. Do not add hosted infrastructure or a new website feature. Keep closed channels until staff verify the transcript and preserve necessary attachments; only staff manually delete channels. No automatic retention period or reopening deadline. Do not DM transcripts.

Cost: staff must periodically manage retained channels and attachments themselves. Transcript verification cannot protect against independent Discord administrator deletion.

## Proposed implementation choices (not additional product scope)

- Use a single durable reservation row per guild/member, plus small per-ticket operation metadata, instead of a workflow engine or application-only lock. Existing legacy duplicates require manual resolution and must not be silently changed.
- Use the existing resource mapping system for a `ticket_support_role` key. Require explicit readiness review for legacy channels and role/log remaps. A configuration change never authorizes historical access by itself.
- Keep one reusable panel and one header per ticket. Allow confirmed administrator repair when an external write has an uncertain outcome. Avoid automatic repeated Discord POSTs. A low-volume server can tolerate manual intervention for rare ambiguous requests.
- Keep Control type updates database-only and require the operator to refresh the panel in Discord. The existing refresh action, where supported, uses the same canonical-panel operation. This preserves page-save atomicity and avoids website scope creep.
- Keep transcript exports as plain text uploaded to restricted Discord logs. Store delivery metadata and file references, not a new permanent archive; record actual coverage and manual attachment-preservation needs.

These choices fit the revised specification. The owner has authorized implementation in an isolated workspace, not commits, pushes, live configuration changes or deployment. If preflight reveals an incompatible security or platform constraint, amend the spec/decision record before coding the affected behavior.

## Local baseline reconciliation (2026-12-06)

The actual local main is 26fbbbc212d4b86961e7687ec22faa215f458025, four commits ahead of GitHub main; database revision 20261119_0011. Use that committed local baseline and the next migration 20261206_0012. Preserve the already-landed per-member locks, conditional state checks, transcript honesty, cache-miss/member resolution, injected views, event-based analytics, explicit transaction sessions, shared runtime and hardened privacy/telemetry foundations. Replace only the remaining insufficient ticket-specific logic. Existing policy excludes tickets from general logs/telemetry; extend durable identity and destination protection without replacing those systems. SQLite now enforces foreign keys in both runtime and migration connections, so a parent-table rebuild must prove transactional preservation of existing child events and indexes or stop. No change in approved behavior, deployment target, infrastructure or feature scope.

Cost: integration against the actual local baseline requires new verification and existing regression compatibility. Benefit: no regressions to the newer foundations and a valid migration chain for the real database. The isolated feature branch alone was fast-forwarded locally; no production branch, uncommitted production policy edit, data or deployment was modified. Do not push the owner’s four local-only commits without authorization.

## Bounded release safety (owner direction after independent review 12094)

Prioritize realistic privacy, authorization, one-active-ticket integrity and truthful transcript coverage. Explicit administrator retry of an absent panel/header is allowed after inspection; only a canonical message is actionable, and an uncertain repeat header does not ping staff again. An ambiguous create is not releasable merely because a channel listing is empty. Manual operational repair is preferred to new automation for rare deleted/remapped resources during unfinished operations. Preserve channels and evidence, pause intake if necessary, and seek owner-authorized targeted maintenance if the original resource cannot be restored. Native Discord administrators can change permissions outside the bot; immediate REST read-back minimizes the window but cannot make remote operations atomic. Do not claim exactly-once Discord side effects.

## Compact panel reference during live acceptance

Keep the full marker in a shorter, lossless base64url representation in the panel footer. Recognize both legacy and compact forms, including disabled panels with no controls. This is only a display-format adjustment; do not change durable identities or recovery behavior.

## Ticket copy polish during live acceptance

Use short sentences and action-oriented recovery guidance; members get useful input errors, ticket references after a reserved creation, or a generic unavailable message instead of internal permission/configuration details. Admin errors retain exact repair actions. Display full recovery identities in compact footers, not truncated hashes; accept the prior formats during refresh/recovery. The operator-facing channel topic, configured topic labels/descriptions, and shared confirmation policy remain unchanged.

## Remove member-visible recovery identifiers

Owner rejected compact visible recovery references. Store exact panel/header identity in existing interactive component metadata, with disabled availability/pending controls where necessary. Register dynamic component dispatch at startup; recognize legacy and compact footer messages until they refresh in place. Once channel opening is durably committed, replace the exact provisioning topic with a human-readable privacy sentinel; both topics remain protected by the existing privacy classifier. Do not change an operator's unrelated topic. A failed cleanup retains the safe original topic. Restricted transcript logs retain their exact recovery metadata.
