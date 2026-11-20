# Hardened Message Logs Specification

Date: 2026-11-20
Status: locked (critiqued by GPT-6.2 Sol High)
Owner decision: Hardened complexity approved; all Discord Gateway intents enabled in Developer Portal.

## Goal

Make `#bot-logs` (`ResourceKey.MESSAGE_LOG`) genuinely useful for server staff by logging real message edit diffs, real deleted message content, bulk delete transcripts, and permanently viewable re-uploads of deleted or removed attachments, without noise, infinite log loops, anonymous identity leaks, SSRF risk, or unbounded disk/RAM growth.

## Privacy and Safety Rules

1. **Strict source channel exclusions (fail closed; checked on both `channel_id` and thread `parent_id`):**
   - Never log or cache DMs (`guild is None`).
   - Never log or cache unresolved channels (if `guild.get_channel_or_thread(channel_id)` is `None`, fail closed and skip).
   - Never log or cache private channels (`@everyone` lacks `view_channel`) or private threads (`channel.is_private()` / `ChannelType.private_thread`).
   - Never log or cache channels under `ResourceKey.TICKET_CATEGORY`.
   - Never log or cache bot or webhook messages (`author.bot` or `webhook_id is not None`) or edits whose author cannot be verified as a non-bot human.
   - Never log or cache messages in `MESSAGE_LOG` itself (prevents recursive log loops).
   - Never log or cache messages in channels listed in `FeatureName.MESSAGE_LOGS` `ignored_channel_ids`.
   - Never log or cache messages in sensitive mapped audit/anonymous channels (`MODERATION_LOG`, `BOT_LOG`, `TICKET_LOGS`, `TICKET_PANEL`, `ANON_QUESTIONS`, `ANON_MESSAGES_PANEL`, `ANON_MESSAGES_SUBMISSIONS`, `ANON_MESSAGES_AUDIT_LOG`, `COMPROMISED_ACCOUNT_TRAP`).
2. **Staff-only log destination check:**
   - Require the resolved `ResourceKey.MESSAGE_LOG` destination channel to deny `@everyone` `view_channel` (staff-only). If misconfigured as public, log a rate-limited warning and skip posting.
3. **Passive analytics remains strictly content-free:**
   - Enabling `ENABLE_MESSAGE_CONTENT=true` in production supports `MessageLogsCog` only.
   - `AnalyticsCog` and passive telemetry (`guild_activity_hourly`, `guild_activity_daily`, `telemetry_coverage`) MUST continue storing zero `user_id`, zero `message_id`, and zero message content.
4. **Bounded, secure local attachment cache:**
   - Stored under a configurable local directory (default `./data/message_log_cache`, gitignored under `data/`). Lazily initialized on first write so tests using `tmp_path` or read-only modes never create directories in the workspace.
   - Filesystem safety: numeric-only paths (`<guild_id>/<message_id>/meta.json` and `<attachment_id>.bin`), reject symlinks along the cache path, enforce directory mode `0o700` and file mode `0o600`, write via atomic temp file + `os.replace`, and prune orphaned temp/blob files on startup.
   - Hard limits:
     - Max single attachment size: `7.5 MiB` (`7_864_320` bytes) to leave safe room for Discord's `8 MiB` multipart request overhead without HTTP 413.
     - Max total cache size on disk (including in-flight temporary bytes): `100 MiB` (`100 * 1024 * 1024` bytes), enforced via oldest-first eviction.
     - Max cached message snapshots: `5,000` messages across guilds, enforced via oldest-first eviction.
     - Auto-expiry TTL: `24 hours`, pruned on startup (when writable), on a 15-minute maintenance sweep, and opportunistically on writes.
   - Download safety:
     - Allowlist ONLY `https://` URLs on `cdn.discordapp.com` or `media.discordapp.net` with `allow_redirects=False` (no SSRF or arbitrary redirects).
     - Stream chunks and abort immediately if received bytes exceed `max_attachment_bytes` (never trust `Content-Length` or `attachment.size` alone).
     - Bound background download tasks: `asyncio.Semaphore(3)` concurrent downloads, max `32` queued/in-flight download tasks (drop excess gracefully with warning), 10s HTTP timeout, tracked in a per-message task map and cancelled/drained cleanly in `cog_unload()`.
   - Serialization & race protection:
     - Serialize cache mutations (`store_snapshot`, `store_attachment_bytes`, `update_edit`, `pop_message`, `evict`) cleanly BEFORE Discord sends.
     - Reject late `store_attachment_bytes` writes if the message was deleted, popped, evicted, or the attachment ID is no longer present on the snapshot (never resurrecting deleted folders).
     - When `on_raw_message_delete` or `on_raw_message_edit` arrives while a download task for that `message_id` is in flight, wait briefly (up to 2s) for the download task to finish before reading and popping/updating the cache so fast post-then-delete still captures attachments.
   - `cutover_read_only=True` MUST block EVERY cache mutation (startup prune, `on_message` caching, edit cache updates, delete pops, and periodic sweeps).

## Logging Behavior

1. **Mention safety:** Every `destination.send(...)` in `#bot-logs` MUST pass `allowed_mentions=discord.AllowedMentions.none()` so deleted or edited `@everyone`/`@here`/role/user pings never re-ping in `#bot-logs`.
2. **Message Arrival (`on_message`):**
   - If `MESSAGE_LOGS` is enabled, not in `cutover_read_only`, and source/destination eligibility pass, immediately persist the message snapshot in `MessageLogCache` and schedule bounded background downloads for attachments with `size <= max_attachment_bytes`.
3. **Message Edit (`on_raw_message_edit`):**
   - Handle partial `payload.data` safely: if `"content"` is absent, preserve prior content; if `"content"` is explicitly `""`, treat as cleared. Same for `"attachments"`: absent preserves prior attachments; explicit `[]` treats all prior attachments as removed.
   - Verify author is a non-bot human (via `payload.data.get("author")`, `cached_message`, or `MessageLogCache`). Skip bots, webhooks, and unverified authors.
   - Prefer newer `payload.cached_message` metadata over stale cache entries when merging, while reading persisted attachment blobs from `MessageLogCache`.
   - **Noise suppression:** If `after` content equals `before` content AND `after` attachment IDs equal `before` attachment IDs (for example Discord link-preview embed unfurls or flag updates), skip silently.
   - Update `MessageLogCache` with the new content and remaining attachments (reading any removed attachment blobs first before removing them from cache).
   - Log a gold `"Message edited"` embed with Channel mention, Author mention + ID, clickable Jump link, Message ID, Before text, After text, and attachment changes. Re-upload any removed cached attachments alongside the embed (chunked within `7.5 MiB` / 10 files per request).
4. **Message Delete (`on_raw_message_delete`):**
   - Await any in-flight download task for `(guild_id, message_id)` up to 2s, then merge `payload.cached_message` with `MessageLogCache` and pop the entry (unless `cutover_read_only=True`).
   - Ignore bots/webhooks when known.
   - Log a red `"Message deleted"` embed with Channel mention, Author mention + ID (or `Unknown (not cached)`), Message ID, Original sent timestamp (when known), Content (`*(empty)*` for attachment-only messages vs `*(message was not cached before deletion)*` when uncached), and Attachments summary with explicit status for any attachment skipped or unavailable.
   - Re-upload cached attachments (or best-effort allowlisted fallback download for `cached_message` attachments not yet on disk) directly to `#bot-logs`, chunking within `7.5 MiB` / 10 files per message. If Discord returns HTTP 413, split smaller and retry; if file upload still fails, always send the text embed with an honest note so the text log is never lost.
5. **Bulk Message Delete (`on_raw_bulk_message_delete`):**
   - Collect matching entries from `payload.cached_messages` and `MessageLogCache` (popping cleanly when not `cutover_read_only`).
   - Log a dark-red `"Bulk message delete"` embed with Channel mention, deleted count, recovered count, and a UTF-8 `.txt` transcript file (counted within Discord's 10-file and `7.5 MiB` per-message limits!) plus bounded re-uploaded attachments (up to 10 attachments / 24 MiB total across chunked follow-ups), noting any omitted count honestly.

## Architecture Requirements

- Pure zero-I/O `src/marwie_bot/features/message_logs/render.py` using `marwie_bot.shared.formatting` constants/helpers (strict Discord 4,096/1,024/6,000 embed limits, zero SQLAlchemy or network imports).
- Independently testable `src/marwie_bot/features/message_logs/cache.py` using `asyncio.to_thread` for disk I/O so the event loop never blocks.
- Thin `src/marwie_bot/features/message_logs/cog.py` wired via `BotRuntime` (`src/marwie_bot/runtime.py`) and `Settings` (`src/marwie_bot/config/settings.py`).
- Zero schema migrations required.
