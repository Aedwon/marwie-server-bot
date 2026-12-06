# Rob-bot command manual

This is the canonical operating manual for Rob-bot's slash commands. It documents the behavior currently implemented in `src/marwie_bot/features/`.

Rob-bot currently registers **46 slash commands**.

## How to read this manual

Command signatures use square brackets because Discord presents slash-command inputs as named option fields:

`/command [option] [optional_option=default]`

The parameter table under each command is authoritative about which options are required or optional.

Example usage is written in a text form that mirrors Discord's option fields:

`/ban member:@Example reason:"Repeated scam links" delete_message_seconds:86400`

You do not need to type literal square brackets or quote marks into Discord. Select the command and fill the fields Discord shows.

### Confirmation applies to every slash command

Every slash command is intercepted by Rob-bot's global confirmation flow before the command callback runs.

1. Fill in the slash command and submit it.
2. Rob-bot shows an ephemeral confirmation with the command, supplied options, description, and any command-specific side-effect detail.
3. Only the person who invoked the command can press **Approve** or **Decline**.
4. **Approve** runs the command. **Decline** runs nothing.
5. The confirmation expires after 60 seconds.

This also applies to read-only commands such as `/ping`, `/rank`, `/profile`, `/leaderboard`, and `/setup status`.

`/setup auto` has an additional mutation confirmation. Its first approval allows discovery and safe binding of existing server resources. If Rob-bot proposes creating Discord resources, remapping an automatic-style binding, or refreshing the self-role panel, it shows those exact changes in a second **Approve changes / Decline changes** prompt.

### Permission terms

- **Administrator** means the Discord Administrator permission.
- **Manage Server** means Discord's `Manage Guild` permission.
- **Moderate Members**, **Kick Members**, **Ban Members**, **Manage Threads**, and **Manage Channels** refer to the matching Discord permissions.
- Commands marked **Anyone** have no Rob-bot staff permission check, although normal Discord command visibility and channel access still apply.
- A command can also require permissions for Rob-bot itself. Those are called out separately.

## Command index

### System and setup

1. `/ping`
2. `/setup auto`
3. `/setup role-panel`
4. `/setup text-channel`
5. `/setup voice-channel`
6. `/setup forum`
7. `/setup category`
8. `/setup role`
9. `/setup feature`
10. `/setup log-ignore`
11. `/setup telemetry`
12. `/setup status`

### Moderation

13. `/warn`
14. `/timeout`
15. `/kick`
16. `/ban`
17. `/unban`
18. `/history`

### Tickets and announcements

19. `/ticket-type add`
20. `/ticket-type disable`
21. `/ticket-type list`
22. `/ticket-panel post`
23. `/announce`
24. `/live`

### Reputation

25. `/rank`
26. `/profile`
27. `/leaderboard`
28. `/reputation award`
29. `/reputation thresholds`

### Quizzes and anonymous features

30. `/quiz add`
31. `/quiz start`
32. `/quiz schedule`
33. `/anonask`
34. `/anonwho`
35. `/anon deploy`
36. `/anon sync`

### Coworking and collaboration

37. `/pomodoro start`
38. `/pomodoro status`
39. `/pomodoro stop`
40. `/lfg`

### AI updates, analytics, and showcase

41. `/ai-source add`
42. `/ai-source list`
43. `/ai-source disable`
44. `/ai-source poll`
45. `/analytics`
46. `/app-of-week`

---

# System and setup

## `/ping`

**Syntax:** `/ping`

**Permission:** Anyone. This command is not restricted to a guild by Rob-bot's implementation.

**What happens:** After approval, Rob-bot reads its current Discord gateway latency, rounds it to milliseconds, and replies with `Pong. <latency>ms`.

**Parameters:** None.

**Side effects:** None beyond sending the latency response.

**Example usage:**

`/ping`

---

## `/setup auto`

**Syntax:** `/setup auto`

**Permission:** Administrator.

**Rob-bot permissions required:** View Channels, Send Messages, Embed Links, Read Message History, Manage Channels, and Manage Roles.

**What happens:** This is the recommended first-run setup command. After the first approval, Rob-bot scans the existing server for the channels, Forum Channels, categories, voice channels, and roles its features need. It normalizes case, decorative emoji, spaces, underscores, and hyphens when comparing names, and it knows explicit aliases used by the community such as `live`, `Create VC`, `Coworking`, and `CO-WORKING SPACE`.

Clear existing matches are stored as resource bindings without renaming, moving, or editing the Discord objects. If multiple suitable matches exist, Rob-bot prefers the oldest matching Discord object. This helps an older founder-created channel win over a newer duplicate created by an earlier setup run.

A valid custom manual mapping whose name is outside the automatic name/alias set stays authoritative.

If discovery still requires a mutation, Rob-bot shows a second private plan before doing it. That plan can contain:

- remapping an automatic-style stored binding to a better existing match;
- creating a missing text channel, voice channel, Forum Channel, category, or role;
- posting or refreshing the Live Notifications self-role panel.

Pressing **Approve changes** applies only the listed mutations. Rob-bot rechecks Administrator permission at this step and denies approval if it cannot verify that permission. Pressing **Decline changes** keeps any safe existing-resource bindings discovered during the first phase, but does not create or modify Discord resources.

Rob-bot never automatically deletes, renames, moves, or merges existing server resources. It also does not delete duplicates left by an older setup run.

**Parameters:** None.

**Important conditions:**

- Discord Community is required only when the approved mutation plan needs Rob-bot to create a new Forum Channel. Existing Forum Channels can still be discovered and bound without that creation step.
- Setup configures infrastructure. It does not invent ticket types, quiz questions, AI feed sources, or community policy choices.

**Example usage:**

`/setup auto`

---

## `/setup role-panel`

**Syntax:** `/setup role-panel`

**Permission:** Administrator.

**Rob-bot permissions required:** View Channels, Send Messages, Embed Links, Read Message History, and Manage Roles.

**What happens:** Rob-bot resolves the stored `role_panel` text channel and `live_ping_role` role, then posts or refreshes the persistent Live Notifications self-role panel. Members can use that button to add or remove the configured Live Notifications role from themselves.

**Parameters:** None.

**Prerequisites:**

- `role_panel` must point to a text channel.
- `live_ping_role` must point to an existing role.
- Rob-bot's highest role must be above the role it needs to grant/remove.

**Example usage:**

`/setup role-panel`

---

## `/setup text-channel`

**Syntax:** `/setup text-channel [key] [channel]`

**Permission:** Administrator.

**What happens:** Replaces the stored Discord resource mapping for the chosen key with the selected text channel. It does not rename, move, create, or edit the channel itself.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `key` | yes | A Rob-bot `ResourceKey` choice | Logical bot resource to bind. Keys whose stored resource type is not `channel` are rejected. |
| `channel` | yes | An existing Discord text channel | Text channel whose Discord ID will be stored for the key. |

**Recommended text-channel keys:** `moderation_log`, `message_log`, `ticket_panel`, `ticket_logs`, `announcements`, `live_announcements`, `role_panel`, `ai_updates`, `quiz_channel`, `anon_questions`, `anon_messages_panel`, `anon_messages_submissions`, `anon_messages_audit_log`, `analytics`, `app_of_the_week`, `collab_lfg`, and `bot_log`.

**Anonymous audit mapping:** When binding `anon_messages_audit_log` manually, choose a separate private text channel that `@everyone` cannot view. It must not be the same channel as `anon_messages_panel` or `anon_messages_submissions`; the anonymous-message feature fails closed if this privacy requirement is not met.

**Important note:** Some logical resources such as `showcase_forum`, `create_workspace_voice`, and `coworking_lounge` also use the generic stored resource type `channel`, but their features expect a Forum Channel or voice channel at runtime. Use `/setup forum` or `/setup voice-channel` for those instead. The storage layer does not currently distinguish every Discord channel subtype.

**Example usage:**

`/setup text-channel key:announcements channel:#🚨-announcements`

---

## `/setup voice-channel`

**Syntax:** `/setup voice-channel [key] [channel]`

**Permission:** Administrator.

**What happens:** Replaces the stored channel mapping with an existing Discord voice channel. It does not edit the voice channel.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `key` | yes | A `ResourceKey` whose stored type is `channel` | Logical resource to bind. |
| `channel` | yes | Existing Discord voice channel | Voice channel whose ID will be stored. |

**Recommended keys:**

- `create_workspace_voice` for the voice channel members join to create temporary workspaces;
- `coworking_lounge` for the configured coworking lounge.

**Example usage:**

`/setup voice-channel key:create_workspace_voice channel:Create VC`

---

## `/setup forum`

**Syntax:** `/setup forum [key] [forum]`

**Permission:** Administrator.

**What happens:** Replaces the stored channel mapping with an existing Discord Forum Channel.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `key` | yes | A `ResourceKey` whose stored type is `channel` | Logical resource to bind. |
| `forum` | yes | Existing Discord Forum Channel | Forum whose Discord ID will be stored. |

**Recommended key:** `showcase_forum`.

**Example usage:**

---

## `/setup category`

**Syntax:** `/setup category [key] [category]`

**Permission:** Administrator.

**What happens:** Replaces a stored category mapping with the selected existing Discord category.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `key` | yes | Category-valued `ResourceKey` | Must be `ticket_category` or `temp_voice_category`. Other resource types are rejected. |
| `category` | yes | Existing Discord category | Category whose Discord ID will be stored. |

**Example usage:**

`/setup category key:temp_voice_category category:CO-WORKING SPACE`

---

## `/setup role`

**Syntax:** `/setup role [key] [role]`

**Permission:** Administrator.

**What happens:** Replaces a stored role mapping with the selected existing Discord role.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `key` | yes | Role-valued `ResourceKey` | `live_ping_role`, `builder_role`, `contributor_role`, or `mentor_role`. |
| `role` | yes | Existing Discord role | Role whose Discord ID will be stored. |

Rob-bot does not grant the role merely because it was mapped. `live_ping_role` is used by the self-role panel and `/live`; Builder, Contributor, and Mentor are managed by reputation thresholds.

**Example usage:**

`/setup role key:live_ping_role role:@Live Notifications`

---

---

## `/setup feature`

**Syntax:** `/setup feature [feature] [enabled]`

**Permission:** Administrator.

**What happens:** Enables or disables one of Rob-bot's feature flags for the current server. Existing data and resource mappings are preserved when a feature is disabled.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `feature` | yes | One of the configured feature choices | `moderation`, `message_logs`, `tickets`, `voice`, `announcements`, `live_announcements`, `reputation`, `quizzes`, `anonymous_questions`, `anonymous_messages`, `coworking`, `ai_updates`, `analytics`, or `showcase`. |
| `enabled` | yes | Boolean `true` or `false` | `true` enables the feature; `false` disables it. |

Features default to enabled if the server has never stored an override.

**Example usage:**

`/setup feature feature:quizzes enabled:false`

---

## `/setup log-ignore`

**Syntax:** `/setup log-ignore [channel] [ignored=true]`

**Permission:** Administrator.

**What happens:** Adds or removes a text channel ID from the message-log ignore list. Ignored channels do not have edited/deleted message events mirrored to the configured `message_log` destination.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `channel` | yes | Existing Discord text channel | Source channel to include or ignore. |
| `ignored` | no | Boolean; default `true` | `true` adds it to the ignore list. `false` removes it from the ignore list. |

**Example usage:**

`/setup log-ignore channel:#moderator-chat ignored:true`

To restore logging:

`/setup log-ignore channel:#moderator-chat ignored:false`

---

## `/setup telemetry`

**Syntax:** `/setup telemetry [enabled] [mode] [add_channel] [remove_channel]`

**Permission:** Administrator.

**What happens:** Configures opt-in passive guild message and voice telemetry for the current server. It updates the `analytics` feature configuration atomically while preserving the `analytics` feature flag and unrelated configuration keys such as `report_cadence_hours` and `excluded_channel_ids`, then invalidates the passive listener eligibility cache immediately.

Only aggregate hourly and daily counts (`human_messages` and `voice_member_minutes`) are collected when enabled; user IDs, channel IDs, and message content are never stored.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `enabled` | yes | Boolean `true` or `false` | `true` enables passive telemetry collection; `false` disables it. |
| `mode` | no | `explicit` or `public_non_sensitive` | Channel selection mode. `explicit` (the initial default) counts only channels in `allowed_channel_ids`; `public_non_sensitive` counts all public non-sensitive channels. If omitted, keeps the current mode. |
| `add_channel` | no | Existing Discord text or voice channel | Adds the channel ID to `allowed_channel_ids` if not already present. |
| `remove_channel` | no | Existing Discord text or voice channel | Removes the channel ID from `allowed_channel_ids`. |

**Privacy rules and exclusions:**

- Channels and voice channels where `@everyone` does not have `View Channel` permission are always excluded, even if listed in `allowed_channel_ids`.
- Private threads are always excluded, even when their parent channel is public and allowlisted.
- Sensitive mapped channels (`moderation_log`, `message_log`, `bot_log`, `ticket_panel`, `ticket_logs`, `ticket_category` children, `anon_questions`, `anon_messages_panel`, `anon_messages_submissions`, `anon_messages_audit_log`, `compromised_account_trap`), `message_logs.ignored_channel_ids`, and `analytics.excluded_channel_ids` are always excluded.
- Both `/setup feature feature:analytics enabled:true` (the default) and `passive_enabled:true` must be active for passive telemetry to record events.

**Failure conditions:**

- Passing the same channel to both `add_channel` and `remove_channel` in one invocation is rejected with an ephemeral error without modifying stored configuration.
- Running outside a server is rejected.

**Example usage:**

`/setup telemetry enabled:true mode:explicit add_channel:#general`

To switch to all public non-sensitive channels:

`/setup telemetry enabled:true mode:public_non_sensitive`

To disable passive telemetry:

`/setup telemetry enabled:false`

---

## `/setup status`

**Syntax:** `/setup status`

**Permission:** Administrator.

**What happens:** Shows a 2-page private setup status summary with `Previous` and `Next` pagination controls bound to the invoking user. Page 1 (`Bot setup: Discord resources`) lists configured Discord resources, resolves existing roles and channels to mentions, marks missing objects as `(stale)` with a stale count in the footer, and displays forum-tag mappings by stored tag ID. Page 2 (`Bot setup: Features and settings`) lists every feature flag with its `enabled` or `disabled` state and summarizes typed settings such as custom reputation thresholds, quiz intervals, ignored log channel counts, anonymous question limits, and passive telemetry configuration.

**Parameters:** None.

This is read-only, but the global confirmation still applies.

**Example usage:**

`/setup status`

---

# Moderation

## Moderation hierarchy rules

`/warn`, `/timeout`, `/kick`, and `/ban` all use the same target validation before the action runs:

- you cannot target yourself;
- the server owner cannot be targeted;
- unless you are the server owner, your highest role must be above the target's highest role;
- Rob-bot's highest role must also be above the target's highest role.

These four commands also require the `moderation` feature to be enabled. `/unban` and `/history` currently do not check that feature toggle.

When a moderation case is recorded, Rob-bot also attempts to post it to the configured `moderation_log` channel. Missing or unavailable audit-log configuration does not erase the database case.

## `/warn`

**Syntax:** `/warn [member] [reason]`

**Permission:** Moderate Members.

**Rob-bot permission required:** Moderate Members.

**What happens:** Validates the moderation hierarchy, records a formal `warn` moderation case, attempts to write the case to the moderation audit channel, attempts to DM the member with the server name and reason, then returns the case number privately to the moderator. A failed DM does not cancel the warning.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `member` | yes | Current member of the Discord server | Member receiving the warning. Must pass the shared hierarchy rules above. |
| `reason` | yes | Text, 1 to 1000 characters | Human-readable reason stored in the moderation case and sent in the member DM. |

**Example usage:**

`/warn member:@Example reason:"Please stop posting promotional links outside self-promo."`

---

## `/timeout`

**Syntax:** `/timeout [member] [minutes] [reason]`

**Permission:** Moderate Members.

**Rob-bot permission required:** Moderate Members.

**What happens:** Validates hierarchy, applies Discord's native member timeout until the requested number of minutes has elapsed, records a `timeout` moderation case with the expiry timestamp, attempts to audit-log the case, attempts to DM the member, and returns the case number privately.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `member` | yes | Current server member | Member to timeout. |
| `minutes` | yes | Integer from 1 to 40320 | Timeout duration in minutes. `40320` is 28 days. |
| `reason` | yes | Text, 1 to 1000 characters | Reason passed to Discord and stored in the case. |

**Example usage:**

`/timeout member:@Example minutes:60 reason:"Continued personal attacks after warning."`

---

## `/kick`

**Syntax:** `/kick [member] [reason]`

**Permission:** Kick Members.

**Rob-bot permission required:** Kick Members.

**What happens:** Validates hierarchy, attempts to DM the member before removal, kicks the member from the server, then records and audit-logs the moderation case. The member is not banned and can rejoin later if they still have a valid way to join.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `member` | yes | Current server member | Member to remove. |
| `reason` | yes | Text, 1 to 1000 characters | Reason passed to Discord and stored in the moderation record. |

A failed pre-kick DM does not stop the kick.

**Example usage:**

`/kick member:@Example reason:"Repeated disruption after staff intervention."`

---

## `/ban`

**Syntax:** `/ban [member] [reason] [delete_message_seconds=0]`

**Permission:** Ban Members.

**Rob-bot permission required:** Ban Members.

**What happens:** Validates hierarchy, attempts to DM the member with the moderation reason, then bans the member. Discord can also delete a requested amount of that member's recent message history as part of the ban. After the Discord ban succeeds, Rob-bot records and audit-logs a `ban` moderation case.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `member` | yes | Current member of this Discord server | The person to ban. Because this option is a Discord `Member`, use `/unban` by user ID for users who are already outside the server. The target must pass the shared moderation hierarchy rules. |
| `reason` | yes | Text, 1 to 1000 characters | Reason passed to Discord, stored in the moderation case, and used in the attempted pre-ban DM. |
| `delete_message_seconds` | no | Integer from 0 to 604800; default `0` | Requests deletion of messages sent by the member during the previous N seconds. `0` deletes no history. `86400` is 24 hours. `604800` is 7 days. |

**Examples:**

Ban without deleting previous messages:

`/ban member:@Example reason:"Confirmed scam campaign"`

Ban and request deletion of the previous 24 hours of the member's messages:

`/ban member:@Example reason:"Confirmed scam campaign" delete_message_seconds:86400`

---

## `/unban`

**Syntax:** `/unban [user_id] [reason]`

**Permission:** Ban Members.

**Rob-bot permission required:** Ban Members.

**What happens:** Parses the supplied Discord user ID, fetches that user from Discord, unbans the account from the current server, then records and audit-logs an `unban` case.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `user_id` | yes | Numeric Discord user ID supplied as text | ID of the banned user. Usernames, display names, and mentions are not accepted by the parser. |
| `reason` | yes | Text, 1 to 1000 characters | Reason passed to Discord and stored in the moderation case. |

This command does not use the member hierarchy validator because a banned account is no longer a guild member. `/unban` checks the `moderation` feature toggle and rechecks live Ban Members permissions for both the moderator and Rob-bot before unbanning.

**Example usage:**

`/unban user_id:123456789012345678 reason:"Appeal approved by staff."`

---

## `/history`

**Syntax:** `/history [member]`

**Permission:** Moderate Members.

**What happens:** Reads the full moderation history for the selected current server member and displays it privately 5 cases per page, newest cases first. Each case entry includes case ID, action, moderator, reason, created time, and an expiry timestamp when the case has one. When at least one case exists, `Previous` and `Next` pagination controls bound to the invoking user navigate across pages with a `Page X of Y (N total)` footer indicator.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `member` | yes | Current Discord server member | Member whose moderation history should be viewed. |

This is read-only. It currently remains available even if the `moderation` feature toggle is disabled.

**Example usage:**

`/history member:@Example`

---

# Tickets and announcements

## `/ticket-type add`

**Syntax:** `/ticket-type add [key] [label] [description]`

**Permission:** Administrator.

**What happens:** Creates a new ticket type, or updates and re-enables the existing ticket type with the same normalized key. Ticket types are the topics in the persistent ticket selector. At most 25 may be enabled.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `key` | yes | Text, 1 to 32 characters | Trimmed and lowercased. After normalization it must start with a letter or digit and contain only `a-z`, `0-9`, `_`, or `-`. Used as the stable internal ticket type key. |
| `label` | yes | Text, 1 to 80 characters | Human-readable option label shown to members. Leading/trailing whitespace is removed. |
| `description` | yes | Text, 1 to 200 characters | Explanation shown with the ticket type. Leading/trailing whitespace is removed. |

Using the same key again updates the label/description and sets that type back to enabled.

**Example usage:**

`/ticket-type add key:bot-help label:"Bot Help" description:"Questions about building, debugging, or deploying bots."`

---

## `/ticket-type disable`

**Syntax:** `/ticket-type disable [key]`

**Permission:** Administrator.

**What happens:** Disables the matching ticket type so it no longer appears in the enabled ticket-type list or member selector. It does not delete past tickets that used that type.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `key` | yes | Text, 1 to 32 characters | Trimmed and lowercased before lookup. |

If the key does not exist, Rob-bot reports that no ticket type was found.

**Example usage:**

`/ticket-type disable key:bot-help`

---

## `/ticket-type list`

**Syntax:** `/ticket-type list`

**Permission:** Administrator.

**What happens:** Shows the server's currently enabled ticket types, ordered by label, with key, label, and description.

**Parameters:** None.

Disabled ticket types are not included in this command's output.

**Example usage:**

`/ticket-type list`

---

## `/ticket-panel post`

**Syntax:** `/ticket-panel post`

**Permission:** Administrator.

**What happens:** Resolves the configured `ticket_panel` text channel, verifies that at least one enabled ticket type exists, then creates or refreshes one canonical Support tickets embed.

**Parameters:** None.

**Prerequisites:**

- `ticket_panel` must point to an existing text channel.
- At least one ticket type must be enabled.

**Panel identity:** refreshes the canonical stored message. Existing unadopted panels or unresolved publication attempts require administrator repair. The panel shows configured topics only when intake and reviewed permissions are ready.

**Example usage:**

`/ticket-panel post`

## `/ticket repair`

**Syntax:** `/ticket repair [action] [ticket] [message]`

**Who can use it:** Administrator, after confirmation.

| Parameter | Required | Accepted value |
| --- | --- | --- |
| `action` | yes | `review-access`, `adopt-panel`, `adopt-header`, `retry`, or `release-creation`. |
| `ticket` | for header adoption or creation release; optional for retry | Positive decimal ticket ID. |
| `message` | for panel/header adoption | Positive decimal Discord message ID. |

Review access after configuring the dedicated support role, category and private log. Adopt only the exact bot-authored panel or ticket header in its expected channel. Retry without IDs reconciles the panel; retry with a ticket ID reconciles pending ticket work. Before a confirmed retry, inspect the channel history and retire duplicate messages manually. If the full marker search finds no panel or header, the confirmed administrator retry may republish it. Automatic recovery does not repeat uncertain publications. Only the stored canonical message accepts controls; a repeated opening header does not ping staff again. No repair deletes channels or messages.

Example: `/ticket repair action:review-access`.

### Related ticket controls

The public selector reads **Choose a topic**. The intake form is **Open a ticket** with Subject and Description fields; the close confirmation uses **Continue** and an optional Reason. Ticket topic updates prompt the administrator to refresh with `/ticket-panel post`. The repair choices are Review access, Use existing panel, Use existing header, Retry ticket or panel, and Release unused reservation; the action values above are unchanged.

Member errors explain the next action without exposing permission or configuration details; administrators still receive specific repair instructions. Panel and ticket headers keep recovery references in Discord component metadata, with no visible technical footer. Existing full and compact footers remain valid until refreshed. Unavailable panels use a disabled status control. The channel topic becomes Private support ticket after opening is committed; both old and new topics retain privacy protections. Restricted transcript logs retain exact delivery references. The Transcript field distinguishes saved, incomplete, failed, unverified and pending; incomplete or unverified transcripts never authorize deletion.

The panel and ticket buttons are Discord component interactions, not slash commands.

### Ticket V2 operation and cleanup

1. Set a dedicated, non-default support role with `/setup role key:ticket_support_role role:<role>`. Configure the ticket category, panel, and a separate restricted ticket-log channel using the existing setup commands. Never use the general message log for ticket transcripts. Rob-bot needs Manage Channels, Manage Roles, View Channel, Read Message History, Send Messages, Embed Links and Attach Files where required. It also needs permission to mention the selected support role and to set every explicit allow/deny overwrite (including restrictions on threads, invites, webhooks, and permission management).
2. Run `/ticket repair action:review-access` as an administrator after inspecting existing ticket and log permissions. Fix unrelated view grants manually; do not move historical transcripts to a public channel. Repeat the review after changing the role, category or log destination. Resolve pending ticket operations and transcript deliveries before replacing these resources. If a change interrupts pending work, restore the former mapping and permissions before retrying. If the original role or destination is gone, keep the ticket and all transcript evidence, pause intake if needed, handle support manually in a private channel, and request owner-authorized targeted maintenance. Do not bypass the stored reservation or mark an unverified export delivered.
3. Add or enable at most 25 ticket types. Run `/ticket-panel post` to publish or refresh the single panel. To adopt an existing bot-authored panel, use `/ticket repair action:adopt-panel message:<message-id>`. Retire obsolete panel messages manually. Pause intake with `/setup feature feature:tickets enabled:false`.
4. Members select a topic and enter a subject (1–100 characters) and description (1–1,000 characters). The bot permits one active or reserved ticket per member. All configured support staff and server administrators can access ticket content. Use another confidential contact if this access is unsuitable.
5. The configured support role or an administrator may claim, close, reopen or retry transcripts through the canonical header. Claim is first-wins, not exclusive ownership. Closing requires an optional reason of up to 1,000 characters (default: Closed by staff.). The bot confirms restricted opener access before recording closure. Missing intake or transcript configuration does not prevent staff from closing a ticket with a reviewed role and verified channel permissions. Discord administrator/owner access cannot be removed by channel overwrites. Reopen restores the ordinary opener's access only if the member still belongs to the server, has no competing ticket, and no transcript operation remains unresolved.
6. Enable Message Content intent in Discord and the bot configuration for complete retrievable text coverage. Forwarded snapshots are not exported; they mark coverage incomplete and must be preserved manually. Closing records a pending export and, if background tasks are enabled, starts delivery after replying. Otherwise use Retry transcript explicitly. A closed channel stays intact; the bot never automatically deletes, archives, or renames it.
7. Before manually deleting a channel, require a verified delivered transcript with complete retrievable-history coverage. Compare it against current history and regenerate it if staff added or edited messages. Save required attachment bytes separately; the transcript contains attachment metadata and expiring URLs, not preserved files. Check related threads and any other evidence. Keep the source if preservation is incomplete.
8. On uncertainty, use the ticket/export reference. `/ticket repair action:retry ticket:<ticket-id>` reconciles safe pending work; omit the ticket ID to repair the panel. `/ticket repair action:adopt-header ticket:<ticket-id> message:<message-id>` adopts a verified bot-authored header in its ticket channel. Ticket/message IDs are positive decimal strings. Review-access takes neither ID; adopt-panel takes only message; adopt-header takes both; retry takes an optional ticket and no message. Release-creation takes a ticket ID and no message ID. Use `/ticket repair action:release-creation ticket:<ticket-id>` only after inspecting Discord and confirming the interrupted creation left no channel (including renamed channels). The bot rechecks the complete guild channel list for the expected name and marker, refuses any match or lookup failure, and records the administrator's action. Only a reserved creation that has not attempted a Discord channel request may be released. A request with an uncertain outcome stays reserved even when the channel list is empty. If no matching channel can be reconciled, preserve the reservation and contact the owner for targeted maintenance. It never deletes evidence or releases an attached reservation. Resolve duplicate or ambiguous Discord effects manually before retrying.

The Control API remains compatible; the separate website may still display V1 instructions. No website changes are included.

---

## `/announce`

**Syntax:** `/announce [channel]`

**Permission:** Manage Server.

**What happens:** After slash-command approval, Rob-bot opens an announcement composer modal for the chosen text channel. Submitting the modal creates an ephemeral preview. From that preview the original author can **Send**, **Edit**, or **Cancel**. The preview buttons are limited to the original author and remain active for up to 10 minutes.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `channel` | yes | Existing Discord text channel | Destination for the final announcement embed. |

**Composer fields:**

| Field | Required | Accepted input |
| --- | --- | --- |
| Title | no | Up to 256 characters. |
| Body | yes | Up to 4000 characters. |
| Footer | no | Up to 2048 characters. |
| Hex color | no | Blank for Discord blurple, or exactly six hexadecimal digits such as `5865F2`; a leading `#` is accepted. |

The final post disables all mentions, so text that looks like `@everyone`, a user mention, or a role mention will not ping anyone through this announcement path.

The `announcements` feature must be enabled. Rob-bot must also be able to send an embed in the selected destination when **Send** is pressed.

**Example usage:**

`/announce channel:#🚨-announcements`

Then fill the modal, review the preview, and press **Send**.

---

## `/live`

**Syntax:** `/live [topic]`

**Discord permission:** Administrator.

**Additional authorization:** Only the Discord account configured as Mar Wie may actually execute this command. Other administrators still fail the runtime authorization check.

**What happens:** Builds a TikTok Live announcement and posts it to the configured `live_announcements` text channel. If that mapping is unavailable, Rob-bot falls back to the general `announcements` channel. If a valid Live Notifications role is configured and Rob-bot can mention it, that role is pinged. Rob-bot never uses `@everyone` or `@here` for this command.

If `MAR_WIE_TIKTOK_URL` is configured, the announcement includes a TikTok link button. If it is not configured, the live announcement still posts without the link button.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `topic` | no | Free-text Discord slash-command string | Optional description of the current stream. Leading/trailing whitespace is removed. Empty/whitespace-only input is treated as omitted. Rob-bot adds no custom length range beyond Discord's own command input limits. |

**Prerequisites:**

- `live_announcements` feature enabled;
- either a valid `live_announcements` or fallback `announcements` text-channel mapping;
- Rob-bot can Send Messages and Embed Links there.

If the Live Notifications role exists but is not mentionable and Rob-bot lacks permission to mention it, the announcement still posts and the invoker is told that the role ping was skipped.

**Examples:**

`/live`

`/live topic:"Building an AI agent from scratch"`

---

# Reputation

## `/rank`

**Syntax:** `/rank [member]`

**Permission:** Anyone.

**What happens:** Shows a compact card titled `Reputation rank` with the selected member's current tier (`Member`, `Builder`, `Contributor`, or `Mentor`), competition rank, total points, and a progress bar toward the next tier (or `Mentor (max tier reached)` at the top tier). If `member` is omitted, the caller is used.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `member` | no | Current Discord server member | Member to inspect. Defaults to you. |

The result is a normal channel response after the private confirmation, not an ephemeral staff-only view.

**Example usage:**

`/rank`

`/rank member:@Example`

---

## `/profile`

**Syntax:** `/profile [member]`

**Permission:** Anyone.

**What happens:** Shows a detailed card titled `Community profile` with the selected member's current tier, competition rank, total points, tier progress, server quiz accuracy, and reputation activity breakdown by event kind. Omit `member` to inspect yourself.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `member` | no | Current Discord server member | Member to inspect. Defaults to you. |

**Example usage:**

`/profile member:@Example`

---

## `/leaderboard`

**Syntax:** `/leaderboard`

**Permission:** Anyone.

**What happens:** Shows a paginated reputation leaderboard titled `Reputation leaderboard` with 10 members per page and `Previous` and `Next` controls bound to the invoking user. Rankings use standard competition ranking (`#1`, `#1`, `#3` on ties), matching `/rank` and `/profile`, with a `Page X of Y (N ranked)` footer. The response is visible in the channel after approval.

**Parameters:** None.

**Example usage:**

`/leaderboard`

---

## `/reputation award`

**Syntax:** `/reputation award [member] [points] [reason]`

**Permission:** Manage Server.

**What happens:** Adds a durable `staff_award` reputation event for the selected member. Positive values award points and negative values deduct points. After the ledger update, Rob-bot attempts to synchronize the member's configured Builder, Contributor, and Mentor roles against the current thresholds.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `member` | yes | Current server member | Member whose reputation total changes. |
| `points` | yes | Integer from `-1000` to `1000`, excluding `0` | Positive awards points; negative deducts points. Although Discord's numeric range includes zero, Rob-bot rejects zero. |
| `reason` | yes | Text, 1 to 200 characters | Stored as the source/reference for the staff award. |

Role synchronization can fail if Rob-bot cannot manage one of the configured reputation roles. The point event itself is still the authoritative reputation record.

**Examples:**

`/reputation award member:@Example points:25 reason:"Detailed answer in code-help"`

`/reputation award member:@Example points:-10 reason:"Reversal of accidental staff award"`

---

## `/reputation thresholds`

**Syntax:** `/reputation thresholds [builder] [contributor] [mentor]`

**Permission:** Manage Server.

**What happens:** Replaces the server's Builder, Contributor, and Mentor point thresholds.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `builder` | yes | Integer 1 to 100000 | Minimum points for Builder. |
| `contributor` | yes | Integer 1 to 100000 | Minimum points for Contributor. Must be above Builder. |
| `mentor` | yes | Integer 1 to 100000 | Minimum points for Mentor. Must be above Contributor. |

All three values must be distinct and strictly increasing: `builder < contributor < mentor`.

Defaults before an override are `50`, `150`, and `500`.

Changing thresholds stores the new policy. The command does not iterate through every server member immediately. Role synchronization occurs when Rob-bot next runs its member-specific reputation role sync, such as after a staff award or eligible message event.

**Example usage:**

`/reputation thresholds builder:50 contributor:150 mentor:500`

---

---

# Quizzes and anonymous features

## `/quiz add`

**Syntax:** `/quiz add [category] [prompt] [option_a] [option_b] [option_c] [option_d] [correct] [explanation]`

**Permission:** Manage Server.

**What happens:** Stores a quiz question with exactly four answer choices. The `correct` value is converted from the human-facing 1 to 4 numbering into the internal A to D answer index.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `category` | yes | Text, 1 to 50 characters | Quiz category shown in the quiz title. |
| `prompt` | yes | Text, 1 to 2000 characters | Question text. |
| `option_a` | yes | Text, 1 to 300 characters | Answer A. |
| `option_b` | yes | Text, 1 to 300 characters | Answer B. |
| `option_c` | yes | Text, 1 to 300 characters | Answer C. |
| `option_d` | yes | Text, 1 to 300 characters | Answer D. |
| `correct` | yes | Integer `1`, `2`, `3`, or `4` | `1=A`, `2=B`, `3=C`, `4=D`. |
| `explanation` | no | Text, 1 to 2000 characters | Optional explanation posted when the quiz closes. |

Whitespace is trimmed before storage. Prompt and all four options must remain non-empty after trimming.

**Example usage:**

`/quiz add category:Python prompt:"Which keyword defines a function?" option_a:def option_b:func option_c:function option_d:lambda correct:1 explanation:"Python uses def to define a named function."`

---

## `/quiz start`

**Syntax:** `/quiz start`

**Permission:** Manage Server.

**What happens:** Resolves the configured `quiz_channel`, selects a random stored quiz question, creates a quiz session, and posts the question with A/B/C/D answer buttons. A manually started session is open for 60 minutes.

**Parameters:** None.

Correct answers award 2 reputation points. Each user can store only one answer for a given quiz session. Once the session's close time is reached, further button attempts are rejected. The background scheduler checks due sessions every 5 minutes and posts the final answer, total/correct count, and explanation if one exists.

If no quiz questions are available, the command reports that no active quiz questions are configured.

**Prerequisite:** `quiz_channel` must point to an existing text channel.

**Example usage:**

`/quiz start`

---

## `/quiz schedule`

**Syntax:** `/quiz schedule [interval_hours]`

**Permission:** Manage Server.

**What happens:** Stores the automatic quiz interval and resets the scheduler's `last_posted_at` timestamp. With background tasks enabled and the quizzes feature on, the scheduler checks every 5 minutes and posts a quiz when the configured interval is due.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `interval_hours` | yes | Integer from 1 to 720 | Number of hours between automatic quiz posts. `720` is 30 days. |

Because the command resets `last_posted_at` to empty, the first automatic quiz can be attempted on the next scheduler check instead of waiting one complete interval before the first post.

**Example usage:**

`/quiz schedule interval_hours:24`

---

## `/anonask`

**Syntax:** `/anonask [question]`

**Permission:** Anyone.

**What happens:** Stores the question together with the submitter's user ID for abuse/audit purposes, then posts only the question itself to the configured anonymous-question text channel. The public embed does not reveal the submitter and explicitly disables mention parsing. The submitter receives a private acknowledgement with the anonymous question number.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `question` | yes | Text, 10 to 4000 characters | Educational or technical question to post anonymously. |

**Prerequisites and limits:**

- `anonymous_questions` feature must be enabled;
- `anon_questions` must point to a text channel;
- default per-user daily limit is 3 questions;
- default per-user cooldown is 10 minutes;
- stored configuration is clamped to a maximum daily limit of 20 and a cooldown between 1 and 1440 minutes.

Anonymous means hidden from the public post, not unknowable to server staff. Authorized staff can resolve the author with `/anonwho`.

**Example usage:**

`/anonask question:"How do I decide whether a task should use an agent or a normal script?"`

---

## `/anonwho`

**Syntax:** `/anonwho [question_id]`

**Permission:** Moderate Members.

**What happens:** Looks up the server's stored anonymous-question record and privately shows the submitting Discord user ID. The response disables mention parsing so it does not ping the identified user.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `question_id` | yes | Positive integer, minimum `1` | Internal anonymous-question number shown on the public question embed. |

This command is intended for deliberate staff abuse/audit review.

**Example usage:**

`/anonwho question_id:12`

---

## Anonymous message panel and replies

The anonymous-message system is a persistent button/modal workflow rather than a member slash command. It is separate from `/anonask` and uses three independently configurable text-channel mappings:

- `anon_messages_panel` — where the persistent **Send Message** panel is kept;
- `anon_messages_submissions` — where numbered anonymous messages and anonymous replies are posted;
- `anon_messages_audit_log` — the private staff destination that receives the submitter identity and submitted content for abuse and safety review.

The panel and submissions mappings may point to the same Discord channel to reproduce the original single-channel layout, or to different channels. The audit mapping must point to a separate private text channel that `@everyone` cannot view; it cannot share the panel or submissions destination. Rob-bot fails closed if that privacy requirement is not met. The `anonymous_messages` feature flag must be enabled. A member must be able to view both the current panel and submissions channels; a persistent button left behind in an old mapping is rejected.

Member flow:

1. Press **Send Message** on the current anonymous-message panel.
2. Enter 10 to 2000 characters in the modal. Leading and trailing whitespace is removed before validation.
3. Rob-bot posts a public embed titled `Anonymous Message #N` in the mapped submissions channel with no member identity and with mention parsing disabled.
4. Rob-bot stores the durable message record and writes the private staff audit entry. Public anonymity therefore means hidden from other members, not hidden from authorized staff.
5. Any anonymous top-level message or anonymous reply has a persistent **Reply Anonymously** button. Replies accept 5 to 2000 characters, are posted as Discord replies, are not numbered, and also disable mention parsing.

With background tasks enabled, Rob-bot checks the panel every 10 minutes. If the tracked panel is no longer the newest message in its mapped panel channel, Rob-bot removes the old tracked panel when possible and posts a fresh one at the bottom. If the panel mapping moves, Rob-bot uses durable panel state to clean up the previously tracked panel before posting in the new channel.

When a tracked top-level anonymous message is deleted, Rob-bot soft-deletes its durable record and queues a renumber pass. Active top-level messages are kept contiguous as `#1`, `#2`, and so on. Anonymous replies do not affect numbering. `/anon sync` can also reconcile messages that were deleted while Rob-bot was offline.

---

## `/anon deploy`

**Syntax:** `/anon deploy`

**Permission:** Administrator.

**What happens:** Forces an immediate anonymous-message panel deployment. Rob-bot resolves all three anonymous-message mappings, removes the previously tracked panel when possible, posts a fresh persistent panel in `anon_messages_panel`, saves its Discord message ID, and privately confirms the current panel, submissions, and staff-audit destinations.

**Parameters:** None.

**Prerequisites:**

- `anon_messages_panel`, `anon_messages_submissions`, and `anon_messages_audit_log` must each resolve to an existing text channel;
- `anon_messages_audit_log` must be a separate private channel from the panel and submissions destinations, and `@everyone` must not be able to view it;
- in the panel channel, Rob-bot needs View Channel, Send Messages, Embed Links, Read Message History, and Manage Messages so it can keep the panel sticky and replace the previous tracked panel;
- members who use the panel must have access to both the mapped panel and submissions channels;
- actual anonymous posting also requires Rob-bot to be able to View Channel, Send Messages, and Embed Links in both the submissions and audit destinations.

If a required mapping is missing or the audit mapping is public/shared with a public anonymous-message destination, Rob-bot fails closed and asks the administrator to correct the mappings. If panel permissions are insufficient, deployment fails closed and reports that the panel could not be deployed.

**Example usage:**

`/anon deploy`

---

## `/anon sync`

**Syntax:** `/anon sync`

**Permission:** Administrator.

**What happens:** Reconciles durable top-level anonymous-message records against the currently mapped `anon_messages_submissions` channel. Rob-bot checks each tracked Discord message, marks missing messages deleted, rebuilds the contiguous number sequence, and edits only embeds whose `Anonymous Message #N` title needs correction. Replies are ignored by the numbering pass.

The sync is restart-safe because numbering state is stored in the database. When a missing Discord message is discovered, Rob-bot performs another pass so later messages can close the numbering gap. Corrected display numbers are persisted after successful Discord edits.

**Parameters:** None.

**Prerequisite:** `anon_messages_submissions` must resolve to an existing text channel. Rob-bot also needs normal message-history/fetch and edit access in that destination for reconciliation to succeed.

If no tracked top-level anonymous messages remain, Rob-bot reports that there is nothing to sync. Individual Discord fetch/edit failures are logged and do not cause Rob-bot to invent message state.

**Example usage:**

`/anon sync`

---

# Coworking and collaboration

## `/pomodoro start`

**Syntax:** `/pomodoro start [minutes=25]`

**Permission:** Anyone.

**What happens:** Creates a focus session for the caller in the channel where the command is used. The caller can have only one active Pomodoro session in the server at a time. Rob-bot privately reports the relative end time. A background loop checks every minute and, when the session is due, posts a completion mention in the original channel and marks the session completed.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `minutes` | no | Integer from 5 to 180; default `25` | Focus-session duration. |

The `coworking` feature must be enabled.

**Examples:**

`/pomodoro start`

`/pomodoro start minutes:50`

---

## `/pomodoro status`

**Syntax:** `/pomodoro status`

**Permission:** Anyone.

**What happens:** Privately shows when the caller's active focus session ends. It only checks the caller's own session.

**Parameters:** None.

If there is no active session, Rob-bot says so.

**Example usage:**

`/pomodoro status`

---

## `/pomodoro stop`

**Syntax:** `/pomodoro stop`

**Permission:** Anyone.

**What happens:** Cancels the caller's active Pomodoro session and marks it stopped. It does not stop another member's timer.

**Parameters:** None.

**Example usage:**

`/pomodoro stop`

---

## `/lfg`

**Syntax:** `/lfg [project] [looking_for] [link]`

**Permission:** Anyone.

**What happens:** Posts a structured collaboration embed to the configured `collab_lfg` text channel. The embed identifies the caller as the Builder, describes what they are looking for, and optionally shows the supplied project link/text. The acknowledgement sent back to the caller is private and includes the post's jump link.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `project` | yes | Text, 3 to 120 characters | Project name or short title. |
| `looking_for` | yes | Text, 3 to 500 characters | Skills, collaborator type, help, or contribution being requested. |
| `link` | no | Text, 1 to 500 characters | Optional project link. The current implementation does not validate that this field is actually a URL. |

The destination post disables mention parsing.

**Prerequisite:** `collab_lfg` must point to a text channel.

**Example usage:**

`/lfg project:"Open-source prompt evaluator" looking_for:"Python contributor to improve test coverage" link:"https://github.com/example/project"`

---

# AI updates, analytics, and showcase

## `/ai-source add`

**Syntax:** `/ai-source add [name] [url] [category]`

**Permission:** Manage Server.

**What happens:** Creates an RSS/Atom feed source for the current server. If the same exact URL already exists in that server, Rob-bot updates its name and category and re-enables it instead of creating a second source.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `name` | yes | Text, 1 to 100 characters | Human-readable source name. Trimmed before storage. |
| `url` | yes | Text, 8 to 1000 characters | Feed URL. Must parse as `http://` or `https://` and include a network host. Trimmed before storage. |
| `category` | yes | Text, 1 to 50 characters | Source category shown on posted AI-update embeds. Trimmed before storage. |

The command does not prove that the URL is a valid RSS/Atom feed at add time. Feed retrieval/parsing happens when it is polled.

**Example usage:**

`/ai-source add name:"OpenAI News" url:"https://example.com/feed.xml" category:AI`

---

## `/ai-source list`

**Syntax:** `/ai-source list`

**Permission:** Manage Server.

**What happens:** Privately lists all configured AI feed sources for the current server, including disabled sources, with source ID, name, category, on/off state, and URL.

**Parameters:** None.

Source IDs from this list are used by `/ai-source disable`.

**Example usage:**

`/ai-source list`

---

## `/ai-source disable`

**Syntax:** `/ai-source disable [source_id]`

**Permission:** Manage Server.

**What happens:** Disables the feed source with the supplied database ID if it belongs to the current server. It does not delete previously posted feed items or the source record.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `source_id` | yes | Positive integer, minimum `1` | Source ID shown by `/ai-source list`. |

If the ID is absent or belongs to another server, Rob-bot reports `Source not found.`

**Example usage:**

`/ai-source disable source_id:3`

---

## `/ai-source poll`

**Syntax:** `/ai-source poll`

**Permission:** Manage Server.

**What happens:** Uses the normal global command confirmation first. After confirmation, Rob-bot fetches every enabled AI feed source for the current server, parses each feed, considers up to the last 10 parsed items per source, removes candidates whose dedupe keys are already stored, and returns a private preview. Fetching the preview publishes nothing and does not mark candidates as posted or checked.

The preview shows exactly the bounded candidate set eligible for that Post action, with at most 20 displayed candidates. Candidates that do not fit in the current complete Discord review are left untouched for a later manual poll. Choose **Post** to publish exactly the displayed candidates, or **Cancel** to close the preview with no feed mutation. The preview expires after 60 seconds; an expired preview cannot be posted.

Before **Post** publishes anything, Rob-bot rechecks Manage Server permission, the `ai_updates` feature, the current Mappings-owned `ai_updates` destination, Rob-bot's destination permissions, enabled-source state, the exact preview candidate identities, and dedupe state. If permission is lost, the feature is disabled, the destination changes or becomes unavailable, a source changes, the candidate set changes, or dedupe state changes after preview, the action fails closed and nothing new is published from that preview. Fetch a new preview before trying again.

If an unexpected publication or service failure occurs, Rob-bot closes that preview, reports a sanitized private failure, logs server-side context, and requires a new preview. Do not blindly retry the old preview. Only the **Post** button can publish a manual preview.

A feed fetch or parse failure contributes no candidates from that source to the manual preview and is logged server-side. It does not switch the command to the automatic polling path.

**Parameters:** None.

With background tasks enabled, enabled sources are still polled automatically every 30 minutes. Scheduled polling remains automatic and does not wait for a manual preview or a Post/Cancel choice.

**Example usage:**

`/ai-source poll`

---

## `/analytics`

**Syntax:** `/analytics [period]`

**Permission:** Manage Server.

**What happens:** After approval, Rob-bot builds a private aggregate report for the selected rolling UTC window `[period_start, period_end)` and defaults to `7d` (the previous 168-hour UTC window). The reply includes an invoker-bound period picker (`1d`, `3d`, `7d`, `2w`, `1m`, `all`) and four category tabs (`Overview`, `Operations`, `Community`, `Activity`) with trend sparklines and coverage notices. The report covers moderation cases, tickets opened, tickets closed (closure events and distinct tickets closed), tickets reopened, open ticket backlog, median close time, quiz answers, quiz accuracy, published anonymous questions and messages, reputation events, and optional passive message and voice activity when enabled. If there are no quiz answers, quiz accuracy is shown as `No answers` (No answers in this period).

The report is aggregate-only and does not include member-level or raw activity data.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `period` | no | `1d`, `3d`, `7d`, `2w`, `1m`, or `all`; default `7d` | Rolling UTC window to inspect initially. |

This command reads the report on demand and replies privately. Separately, the background automation checks every 6 hours whether a weekly analytics post is due in the configured `analytics` channel.

**Example usage:**

`/analytics`

`/analytics period:1m`

---

## `/app-of-week`

**Syntax:** `/app-of-week [thread]`

**Permission:** Manage Server.

**What happens:** Validates that the selected Discord thread belongs to the configured `showcase_forum` and has not already been spotlighted. It then posts an `App of the Week` embed in the configured `app_of_the_week` text channel with the thread mention, title, and current discussion message count. Rob-bot reserves the thread before sending the embed. A Discord error that confirms the embed was not sent releases the reservation for retry. If delivery is uncertain, Rob-bot keeps the reservation to prevent a duplicate spotlight.

| Parameter | Required | Accepted input | Meaning |
| --- | --- | --- | --- |
| `thread` | yes | Existing Discord thread | Must be a thread under the configured showcase Forum Channel and must not already have been selected. |

**Prerequisites:** both `showcase_forum` and `app_of_the_week` must resolve to the correct Discord object types.

With background tasks enabled, Rob-bot also checks every 12 hours whether seven days have passed since the last spotlight. If one is due, it chooses the unspotlighted active showcase thread with the largest current message count.

**Example usage:**

`/app-of-week thread:My AI Study Planner`

---

# Related non-slash behavior

These are part of Rob-bot's operating surface but are not among the 46 slash commands.

## Live Notifications self-role panel

The persistent button created by `/setup role-panel` lets a member toggle the configured Live Notifications role on themselves. Builder, Contributor, and Mentor are not self-service roles. They are reputation-threshold roles.

The button checks that Rob-bot has Manage Roles, that the target role is not a Discord-managed role, and that Rob-bot's highest role is above it.

## Temporary voice workspaces

There is no slash command for creating a temporary voice workspace. When the `voice` feature is enabled and a member joins the voice channel mapped as `create_workspace_voice`, Rob-bot creates a new voice channel named `<display name>'s workspace`, normally under `temp_voice_category`, grants that member voice/channel-management permissions, records the channel, and moves them into it.

The temporary channel is deleted when it becomes empty. A reconciliation loop runs every 5 minutes so empty or manually deleted temporary channels are cleaned up after restarts or missed events.

## Message edit/delete logs

There is no slash command that manually logs a message. When `message_logs` is enabled, Rob-bot listens for message edit/delete events and mirrors them to the configured `message_log` channel unless the source channel was added to the ignore list with `/setup log-ignore`.

Full message content depends on what Discord provides to the bot and on Message Content intent/cache availability. When content is unavailable, the log explicitly marks it unavailable instead of inventing text.

## Reputation from ordinary messages

When the `reputation` feature is enabled, an eligible member message can create a `community_message` reputation event worth 1 point. Rob-bot limits this automatic message award to at most one such event per member every 10 minutes. When it awards this event, it also attempts to synchronize configured Builder, Contributor, and Mentor roles for that member.

# Keeping this manual current

`docs/commands.md` is the canonical slash-command manual. Any code change that adds, removes, renames, changes options for, changes permissions for, or materially changes the behavior of a slash command must update this file in the same change.

The command implementation remains authoritative if documentation and source ever disagree. Treat a disagreement as a documentation defect to fix, not as permission to guess at runtime behavior.
