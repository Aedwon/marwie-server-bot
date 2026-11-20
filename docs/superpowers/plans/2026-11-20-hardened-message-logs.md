# Hardened Message Logs Implementation Plan

> **For agentic workers:** Execute tasks strictly sequentially using TDD (write failing test -> confirm expected failure -> write smallest passing implementation -> run focused tests -> run `.venv/bin/python scripts/verify.py`). Never touch `./data/marwie.db`, `api/`, `docs-site/`, or `web-tests/`.

Date: 2026-11-20
Status: locked (critiqued and hardened after GPT-6.2 Sol High review)
Spec: `docs/superpowers/specs/2026-11-20-hardened-message-logs.md`

**Goal:** Replace the minimal empty-prone `MessageLogsCog` with a hardened, privacy-safe message edit, delete, and bulk-delete logger backed by a bounded 24-hour / 100 MiB local attachment cache and pure `render.py` builders.

**Architecture:** `MessageLogCache` (`message_logs/cache.py`) stores bounded message snapshots and atomic numeric-only attachment blobs under `./data/message_log_cache` (`0o700`/`0o600`, no symlinks, offloaded via `asyncio.to_thread`, lazily initialized on first write). Pure `message_logs/render.py` builds length-safe Discord embeds, bulk-delete transcripts, and multipart-budgeted (`7.5 MiB`, max 10 files) upload batches with zero I/O. Thin `MessageLogsCog` (`message_logs/cog.py`) enforces fail-closed channel/thread/category/destination privacy checks, preserves partial `RawMessageUpdateEvent` fields while suppressing non-content/non-attachment noise, streams allowlisted HTTPS Discord CDN URLs without redirects under a bounded concurrency semaphore and queue cap, waits briefly for in-flight downloads on instant delete/edit, sends with `AllowedMentions.none()`, splits on HTTP 413 while always preserving text logs, and honors `cutover_read_only` across every cache operation.

---

## File Table

| Path | Action | Purpose |
| --- | --- | --- |
| `src/marwie_bot/config/settings.py` | modify | Add `message_log_cache_dir`, `message_log_cache_max_bytes` (100 MiB), `message_log_max_attachment_bytes` (7.5 MiB), `message_log_cache_ttl_hours` (24), `message_log_cache_max_messages` (5000) |
| `src/marwie_bot/features/message_logs/cache.py` | create | Bounded local `MessageLogCache`, `CachedAttachment`, `CachedMessageSnapshot`, numeric path safety + symlink rejection + `0o700`/`0o600`, atomic temp-file + `os.replace`, orphan startup pruning, allowlisted HTTPS Discord CDN streaming download (`allow_redirects=False`), serialized mutations rejecting late writes after pop/eviction/removal |
| `src/marwie_bot/features/message_logs/render.py` | create | Pure zero-I/O renderers: `render_message_edit_embed`, `render_message_delete_embed`, `render_bulk_delete_embed`, `format_bulk_delete_transcript`, `batch_upload_files` (`7.5 MiB` multipart budget + max 10 files including transcripts) |
| `src/marwie_bot/features/message_logs/cog.py` | modify | Thin Discord listeners (`on_message`, `on_raw_message_edit`, `on_raw_message_delete`, `on_raw_bulk_message_delete`), fail-closed source & staff-only destination eligibility checks, partial edit field handling + unverified author skip, bounded download semaphore (3) + task queue cap (32) + brief wait on instant delete/edit, `AllowedMentions.none()`, HTTP 413 split & text-preserving fallback, 15m prune loop, full `cutover_read_only` blocking, clean `cog_unload` |
| `src/marwie_bot/runtime.py` | modify | Construct and expose `message_log_cache: MessageLogCache` on `BotRuntime` (respecting `settings.cutover_read_only` and `settings.message_log_cache_dir`) |
| `tests/test_architecture_contracts.py` | modify | Ensure `Settings` inside `test_all_slash_commands_documented_in_commands_manual` uses `tmp_path` for `message_log_cache_dir` so tests never touch repo `./data/` |
| `tests/test_runtime_composition.py` | modify | Ensure runtime composition tests pass `tmp_path` for `message_log_cache_dir` and verify `runtime.message_log_cache` wiring |
| `tests/test_message_logs.py` | create | Comprehensive TDD suite covering cache caps/TTL/restart/symlinks/orphans/late-write rejection, allowlisted streaming downloads, pure renderers/embed limits/batching, partial edit payloads & noise suppression, instant post-then-delete race, HTTP 413 split & text fallback, bulk delete transcripts, fail-closed privacy & staff-only destination checks, `AllowedMentions.none()`, `cutover_read_only` mutation blocking, and `cog_unload` cleanup |

---

## Tasks

### Task 1: Bounded Local `MessageLogCache`, Allowlisted Streaming Downloader, and Settings

**Files:**
- Modify: `src/marwie_bot/config/settings.py`
- Create: `src/marwie_bot/features/message_logs/cache.py`
- Create: `tests/test_message_logs.py`

- [ ] **Step 1: Write failing tests in `tests/test_message_logs.py`**
  - Snapshot `store` / `get` / `update_edit` / `pop` persists across fresh `MessageLogCache` instances (simulating restart) and uses numeric-only `<guild_id>/<message_id>/<attachment_id>.bin` paths with `0o700` dirs / `0o600` files.
  - Reject symlinks inside cache directory and sanitize display filenames (`../../etc/passwd` never escapes disk path and gets safe display name).
  - Late `store_attachment_bytes` after `pop`, eviction, or attachment removal on edit is rejected cleanly without recreating deleted folders.
  - Orphaned `.tmp` or unindexed `.bin` files left from a crash are pruned cleanly on startup sweep.
  - Single attachment exceeding `max_attachment_bytes` (7.5 MiB) is rejected; streaming download aborts when streamed chunks exceed limit even if `Content-Length` lies; non-Discord URLs, HTTP (non-HTTPS), and HTTP redirects are rejected (`allow_redirects=False`).
  - `max_total_bytes` (including reserved temporary bytes) and `max_messages` caps evict oldest entries cleanly; `prune(now)` deletes expired 24h entries and empty parent dirs.
  - `read_only=True` blocks EVERY mutation (startup prune, store, store_blob, update_edit, pop, prune) without touching disk.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_message_logs.py -k cache -v`
- [ ] **Step 3: Implement `settings.py` fields and `src/marwie_bot/features/message_logs/cache.py`**
- [ ] **Step 4: Run focused tests and verify PASS**

---

### Task 2: Pure Zero-I/O `message_logs/render.py`

**Files:**
- Create: `src/marwie_bot/features/message_logs/render.py`
- Modify: `tests/test_message_logs.py`

- [ ] **Step 1: Write failing tests in `tests/test_message_logs.py`**
  - `render_message_edit_embed` includes channel, author, jump URL, message ID, before/after text, and attachment changes; 3,000-char text stays strictly within 1,024-char field and 6,000-char total embed limits.
  - `render_message_delete_embed` distinguishes attachment-only empty content (`*(empty)*`) from uncached content (`*(message was not cached before deletion)*`), includes sent timestamp when known, and formats attachment statuses cleanly.
  - `render_bulk_delete_embed` and `format_bulk_delete_transcript` render chronological transcripts cleanly.
  - `batch_upload_files` packs files (including transcripts) into request batches where every batch has `<= 10` files and `<= 7.5 MiB` combined payload bytes.
  - Confirm `tests/test_architecture_contracts.py` passes (zero SQLAlchemy imports in `render.py`).
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_message_logs.py -k render -v`
- [ ] **Step 3: Implement `src/marwie_bot/features/message_logs/render.py`**
- [ ] **Step 4: Run focused tests and verify PASS**

---

### Task 3: Hardened `MessageLogsCog` and `BotRuntime` Wiring

**Files:**
- Modify: `src/marwie_bot/runtime.py`
- Modify: `src/marwie_bot/features/message_logs/cog.py`
- Modify: `tests/test_architecture_contracts.py`
- Modify: `tests/test_runtime_composition.py`
- Modify: `tests/test_message_logs.py`

- [ ] **Step 1: Write failing tests in `tests/test_message_logs.py`**
  - Fail-closed privacy exclusions: DMs, unresolved source channel, private channel (`everyone_can_view=False`), private thread, channel under `TICKET_CATEGORY`, ignored channel & thread under ignored channel, sensitive mapped channels (`ANON_*`, `MODERATION_LOG`, `MESSAGE_LOG`, `BOT_LOG`, `TICKET_LOGS`, `TICKET_PANEL`, `COMPROMISED_ACCOUNT_TRAP`), and misconfigured public `MESSAGE_LOG` destination all produce ZERO cache writes and ZERO log sends.
  - Partial `RawMessageUpdateEvent` handling: omitted `"content"` preserves prior text; explicit `"content": ""` logs clear; omitted `"attachments"` preserves prior attachments; explicit `"attachments": []` logs attachment removal and re-uploads removed blobs; identical content + identical attachments (e.g. embed unfurl) logs NOTHING; bot/webhook/unverified authors log NOTHING.
  - Real edit with `cached_message is None` recovers `Before` text from `MessageLogCache`, updates cache cleanly so a second edit shows edit 1 -> edit 2, and prefers newer `cached_message` metadata when present.
  - Instant post-then-delete race: when `on_raw_message_delete` fires while `on_message` background download is in flight, it waits briefly, captures the downloaded bytes, re-uploads to `#bot-logs`, and pops the cache cleanly; a late write after pop cannot resurrect the deleted folder.
  - Mention safety & HTTP 413 recovery: EVERY send uses `AllowedMentions.none()`; HTTP 413 splits a multi-file batch into smaller sends; unrecoverable upload error still sends the text embed log with an honest note.
  - Bulk delete logs embed + `.txt` transcript + bounded re-uploaded attachments within 10-file / `7.5 MiB` batch limits.
  - Queue cap (32), `cutover_read_only=True` blocking all cache mutations, and `cog_unload()` cancelling tasks/loops cleanly.
- [ ] **Step 2: Run focused tests and verify failure**
  - Run: `.venv/bin/pytest tests/test_message_logs.py -k cog -v`
- [ ] **Step 3: Wire `BotRuntime`, update `test_architecture_contracts.py` / `test_runtime_composition.py` to use `tmp_path`, and implement hardened `MessageLogsCog`**
- [ ] **Step 4: Run full verification gate**
  - Run: `.venv/bin/python scripts/verify.py` (confirm all 7 gates exit `0`, zero web changes, zero touches to `./data/marwie.db` or repo `./data/message_log_cache`).
