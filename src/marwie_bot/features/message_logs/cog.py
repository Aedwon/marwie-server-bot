from __future__ import annotations

import asyncio
import io
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, suppress
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

import aiohttp
import discord
from discord.ext import commands, tasks

from marwie_bot.config.resources import FeatureName, ResourceKey
from marwie_bot.config.settings import Settings
from marwie_bot.features.configuration.schemas import MessageLogsConfig
from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService
from marwie_bot.features.message_logs.cache import (
    DEFAULT_MAX_ATTACHMENT_BYTES,
    AttachmentDownloadError,
    CachedAttachment,
    CachedMessageSnapshot,
    MessageLogCache,
    download_discord_attachment,
    is_allowed_attachment_url,
    sanitize_filename,
)
from marwie_bot.features.message_logs.render import (
    MAX_BATCH_PAYLOAD_BYTES,
    MAX_FILES_PER_MESSAGE,
    AttachmentStatusLine,
    BulkDeleteEntry,
    UploadFileSpec,
    batch_upload_files,
    format_bulk_delete_transcript,
    render_bulk_delete_embed,
    render_message_delete_embed,
    render_message_edit_embed,
)
from marwie_bot.features.tickets.permissions import is_ticket_topic
from marwie_bot.runtime import require_runtime
from marwie_bot.shared.formatting import DISCORD_EMBED_TOTAL_LIMIT

if TYPE_CHECKING:
    from discord.types.message import Attachment as AttachmentPayload
    from discord.types.message import Message as MessagePayload

logger = logging.getLogger(__name__)

MAX_CONCURRENT_DOWNLOADS = 3
MAX_QUEUED_DOWNLOAD_TASKS = 32
DOWNLOAD_TIMEOUT_SECONDS = 10.0
INFLIGHT_WAIT_SECONDS = 2.0
PUBLIC_DESTINATION_WARNING_SECONDS = 300
MAX_BULK_ATTACHMENTS = 10
MAX_BULK_ATTACHMENT_BYTES = 24 * 1024 * 1024
SENSITIVE_RESOURCE_KEYS = frozenset(
    {
        ResourceKey.MESSAGE_LOG,
        ResourceKey.MODERATION_LOG,
        ResourceKey.BOT_LOG,
        ResourceKey.TICKET_LOGS,
        ResourceKey.TICKET_PANEL,
        ResourceKey.ANON_QUESTIONS,
        ResourceKey.ANON_MESSAGES_PANEL,
        ResourceKey.ANON_MESSAGES_SUBMISSIONS,
        ResourceKey.ANON_MESSAGES_AUDIT_LOG,
        ResourceKey.COMPROMISED_ACCOUNT_TRAP,
    }
)
THREAD_TYPES = (
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
    discord.ChannelType.news_thread,
)
PoppedMessage = tuple[CachedMessageSnapshot, dict[int, bytes]]


def _viewable(channel: Any, role: discord.Role) -> bool | None:
    try:
        return channel.permissions_for(role).view_channel is True
    except (AttributeError, discord.ClientException):
        return None


def _id(value: object) -> int | None:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        return int(value) or None
    return None


def _upload_spec(attachment: CachedAttachment, data: bytes | None) -> UploadFileSpec | None:
    if data is None or len(data) > MAX_BATCH_PAYLOAD_BYTES:
        return None
    return UploadFileSpec(attachment.filename, data)


def _status(attachment: CachedAttachment, file: UploadFileSpec | None) -> AttachmentStatusLine:
    if file is not None:
        return AttachmentStatusLine(attachment, "re_uploaded")
    if attachment.status == "skipped_too_large":
        return AttachmentStatusLine(attachment, "too_large")
    if attachment.status == "skipped_disallowed_url":
        return AttachmentStatusLine(attachment, "disallowed_url")
    return AttachmentStatusLine(attachment, "unavailable")


class MessageLogsCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        resources: ResourceService,
        features: FeatureConfigService,
        cache: MessageLogCache,
        *,
        settings: Settings | None = None,
        http_session: aiohttp.ClientSession | None = None,
        clock: Callable[[], datetime] | None = None,
        protected_channels: Callable[[int], Awaitable[frozenset[int]]] | None = None,
    ) -> None:
        self.bot = bot
        self.resources = resources
        self.features = features
        self.cache = cache
        self._protected_channels = protected_channels
        settings = settings or getattr(bot, "settings", None)
        self._read_only = getattr(settings, "cutover_read_only", False)
        self._enable_background_tasks = getattr(settings, "enable_background_tasks", False)
        self._max_attachment_bytes = getattr(
            settings, "message_log_max_attachment_bytes", DEFAULT_MAX_ATTACHMENT_BYTES
        )
        self._clock = clock or discord.utils.utcnow
        self._http_session = http_session
        self._owns_http_session = http_session is None
        self._download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
        self._download_tasks: dict[tuple[int, int], asyncio.Task[None]] = {}
        self._pending_downloads: dict[tuple[int, int], deque[CachedAttachment]] = {}
        self._queued_attachment_ids: dict[tuple[int, int], set[int]] = {}
        self._fallback_download_tasks: set[asyncio.Task[bytes]] = set()
        self._unloading = False
        self._message_locks: WeakValueDictionary[tuple[int, int], asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._public_destination_warnings: dict[int, float] = {}

    async def cog_load(self) -> None:
        self._unloading = False
        if not self._read_only:
            await self.cache.startup_sweep()
            if self._enable_background_tasks:
                self._maintenance.start()

    async def cog_unload(self) -> None:
        self._unloading = True
        downloads = [*self._download_tasks.values(), *self._fallback_download_tasks]
        for task in downloads:
            task.cancel()
        pending = list(downloads)
        maintenance = self._maintenance.get_task()
        if maintenance is not None and self._maintenance.is_running():
            self._maintenance.cancel()
            pending.append(maintenance)
        await asyncio.gather(*pending, return_exceptions=True)
        self._download_tasks.clear()
        self._pending_downloads.clear()
        self._queued_attachment_ids.clear()
        self._fallback_download_tasks.clear()
        if self._owns_http_session and self._http_session is not None:
            await self._http_session.close()
            self._http_session = None

    @tasks.loop(minutes=15)
    async def _maintenance(self) -> None:
        try:
            await self.cache.prune()
        except Exception:
            logger.exception("Could not prune the message log cache")

    async def _destination(
        self, guild: discord.Guild | None, source_channel_id: int
    ) -> discord.TextChannel | None:
        if guild is None or guild.default_role is None:
            return None
        config = await self.features.get(guild.id, FeatureName.MESSAGE_LOGS)
        if not config.enabled:
            return None
        try:
            ignored = MessageLogsConfig.from_config(config.config).ignored_channel_ids
        except ValueError:
            logger.warning("Invalid message log configuration for guild %s", guild.id)
            return None

        source = guild.get_channel_or_thread(source_channel_id)
        if source is None:
            return None
        if is_ticket_topic(getattr(source, "topic", None)):
            return None
        source_ids = {source_channel_id}
        category_ids = {getattr(source, "category_id", None)}
        role = guild.default_role
        if (
            isinstance(source, discord.Thread)
            or getattr(source, "type", None) in THREAD_TYPES
            or (hasattr(source, "parent_id") and hasattr(source, "is_private"))
        ):
            if getattr(source, "type", None) == discord.ChannelType.private_thread or (
                hasattr(source, "is_private") and source.is_private()
            ):
                return None
            parent_id = getattr(source, "parent_id", None)
            parent = getattr(source, "parent", None)
            if parent is None and parent_id is not None:
                parent = guild.get_channel(parent_id)
            if (
                parent is None
                or not _viewable(parent, role)
                or is_ticket_topic(getattr(parent, "topic", None))
            ):
                return None
            source_ids.add(parent_id if parent_id is not None else parent.id)
            category_ids.add(getattr(parent, "category_id", None))
        if not _viewable(source, role) or source_ids.intersection(ignored):
            return None

        mapped = {
            record.key: record.discord_id
            for record in await self.resources.list_for_guild(guild.id)
        }
        ticket_category = mapped.get(ResourceKey.TICKET_CATEGORY)
        if ticket_category is not None and ticket_category in source_ids | category_ids:
            return None
        if any(mapped.get(key) in source_ids for key in SENSITIVE_RESOURCE_KEYS):
            return None
        protected: frozenset[int] = frozenset()
        if self._protected_channels is not None:
            try:
                protected = await self._protected_channels(guild.id)
            except Exception:
                logger.exception("Could not classify ticket privacy for guild %s", guild.id)
                return None
        if source_ids.intersection(protected):
            return None
        destination_id = mapped.get(ResourceKey.MESSAGE_LOG)
        if destination_id is None:
            return None
        destination = guild.get_channel(destination_id)
        if not isinstance(destination, discord.TextChannel):
            return None
        if destination_id in protected or is_ticket_topic(getattr(destination, "topic", None)):
            return None
        if (
            ticket_category is not None
            and getattr(destination, "category_id", None) == ticket_category
        ):
            return None
        if any(
            mapped.get(key) == destination_id
            for key in SENSITIVE_RESOURCE_KEYS - {ResourceKey.MESSAGE_LOG}
        ):
            return None
        public = _viewable(destination, role)
        if public:
            now = self._clock().timestamp()
            last_warning = self._public_destination_warnings.get(guild.id, float("-inf"))
            if now - last_warning >= PUBLIC_DESTINATION_WARNING_SECONDS:
                self._public_destination_warnings[guild.id] = now
                logger.warning("Message log destination is public in guild %s", guild.id)
        return destination if public is False else None

    def _attachment(
        self, attachment_id: int, filename: str, content_type: str | None, size: int, url: str
    ) -> CachedAttachment:
        status = "pending"
        if not is_allowed_attachment_url(url):
            status = "skipped_disallowed_url"
        elif size > self._max_attachment_bytes:
            status = "skipped_too_large"
        return CachedAttachment(
            attachment_id, sanitize_filename(filename), content_type, size, url, status
        )

    def _snapshot(
        self, message: discord.Message, guild_id: int, channel_id: int
    ) -> CachedMessageSnapshot:
        return CachedMessageSnapshot(
            guild_id,
            channel_id,
            message.id,
            message.author.id,
            str(message.author),
            message.author.bot,
            message.created_at,
            self._clock(),
            message.content,
            tuple(
                self._attachment(item.id, item.filename, item.content_type, item.size, item.url)
                for item in message.attachments
            ),
        )

    def _payload_attachments(self, raw: list[AttachmentPayload]) -> tuple[CachedAttachment, ...]:
        return tuple(
            self._attachment(
                attachment_id,
                item["filename"],
                item.get("content_type"),
                item["size"],
                item["url"],
            )
            for item in raw
            if (attachment_id := _id(item["id"])) is not None
        )

    async def _download(self, attachment: CachedAttachment, *, reserve: bool = False) -> bytes:
        async with self._download_semaphore, AsyncExitStack() as stack:
            if reserve:
                await stack.enter_async_context(self.cache.reserve_bytes(attachment.size))
            if self._http_session is None:
                self._http_session = aiohttp.ClientSession()
            return await download_discord_attachment(
                attachment.url,
                max_bytes=self._max_attachment_bytes,
                session=self._http_session,
                timeout_seconds=DOWNLOAD_TIMEOUT_SECONDS,
            )

    async def _cache_downloads(
        self, key: tuple[int, int], attachments: deque[CachedAttachment]
    ) -> None:
        try:
            while attachments:
                attachment = attachments.popleft()
                try:
                    data = await self._download(attachment, reserve=True)
                except AttachmentDownloadError:
                    continue
                await self.cache.store_attachment_bytes(*key, attachment.attachment_id, data)
        except Exception:
            logger.exception("Could not cache message log attachments for guild/message %s", key)
        finally:
            self._download_tasks.pop(key, None)
            self._pending_downloads.pop(key, None)
            self._queued_attachment_ids.pop(key, None)

    def _can_queue_download(self, key: tuple[int, int]) -> bool:
        if self._unloading:
            return False
        if (
            len(self._download_tasks) + len(self._fallback_download_tasks)
            >= MAX_QUEUED_DOWNLOAD_TASKS
        ):
            logger.warning(
                "Message log attachment download queue is full for guild/message %s", key
            )
            return False
        return True

    def _queue_downloads(self, snapshot: CachedMessageSnapshot) -> None:
        if self._unloading:
            return
        key = (snapshot.guild_id, snapshot.message_id)
        seen = self._queued_attachment_ids.get(key, set())
        added = [
            item
            for item in snapshot.attachments
            if item.status == "pending" and item.attachment_id not in seen
        ]
        if not added:
            return
        if key in self._download_tasks:
            self._pending_downloads[key].extend(added)
            seen.update(item.attachment_id for item in added)
        elif self._can_queue_download(key):
            pending = deque(added)
            self._pending_downloads[key] = pending
            self._queued_attachment_ids[key] = {item.attachment_id for item in added}
            self._download_tasks[key] = asyncio.create_task(self._cache_downloads(key, pending))

    async def _download_delete_fallback(
        self, key: tuple[int, int], attachment: CachedAttachment
    ) -> bytes | None:
        if not self._can_queue_download(key):
            return None
        task = asyncio.create_task(self._download(attachment))
        self._fallback_download_tasks.add(task)
        try:
            return await task
        finally:
            self._fallback_download_tasks.discard(task)

    async def _wait_for_download(self, guild_id: int, message_id: int) -> None:
        task = self._download_tasks.get((guild_id, message_id))
        if task is not None:
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), INFLIGHT_WAIT_SECONDS)

    def _message_lock(self, guild_id: int, message_id: int) -> asyncio.Lock:
        key = (guild_id, message_id)
        lock = self._message_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._message_locks[key] = lock
        return lock

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        guild = message.guild
        if self._read_only or guild is None or message.author.bot or message.webhook_id is not None:
            return
        async with self._message_lock(guild.id, message.id):
            if await self._destination(guild, message.channel.id) is None:
                return
            snapshot = self._snapshot(message, guild.id, message.channel.id)
            if await self.cache.store_snapshot(snapshot):
                self._queue_downloads(snapshot)

    @staticmethod
    def _edit_author(
        data: MessagePayload, cached: discord.Message | None, before: CachedMessageSnapshot | None
    ) -> tuple[int, str | None] | None:
        author = data.get("author")
        if (
            data.get("webhook_id") is not None
            or (cached is not None and (cached.webhook_id is not None or cached.author.bot))
            or (isinstance(author, dict) and author.get("bot", False) is not False)
            or (before is not None and before.author_is_bot)
        ):
            return None
        if cached is not None:
            return cached.author.id, str(cached.author)
        if isinstance(author, dict) and (author_id := _id(author.get("id"))) is not None:
            name = author.get("username")
            return author_id, name if isinstance(name, str) else None
        if before is not None and before.author_id is not None:
            return before.author_id, before.author_name
        return None

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if payload.guild_id is None:
            return
        guild_id, channel_id, message_id = payload.guild_id, payload.channel_id, payload.message_id
        if not {"content", "attachments"}.intersection(payload.data):
            return
        async with self._message_lock(guild_id, message_id):
            destination = await self._destination(self.bot.get_guild(guild_id), channel_id)
            if destination is None:
                return
            await self._wait_for_download(guild_id, message_id)
            log = await self._build_edit_log(payload, guild_id)
        if log is not None:
            destination = await self._destination(self.bot.get_guild(guild_id), channel_id)
            if destination is not None:
                await self._send_log_with_files(destination, *log)

    async def _build_edit_log(
        self, payload: discord.RawMessageUpdateEvent, guild_id: int
    ) -> tuple[discord.Embed, list[UploadFileSpec]] | None:
        channel_id, message_id = payload.channel_id, payload.message_id
        prior_cache = await self.cache.get_snapshot(guild_id, message_id)
        cached = payload.cached_message
        author = self._edit_author(payload.data, cached, prior_cache)
        if author is None:
            return None
        before = prior_cache if cached is None else self._snapshot(cached, guild_id, channel_id)
        before_content = before.content if before is not None else None
        before_attachments = before.attachments if before is not None else ()
        after_content = payload.data.get("content", before_content)
        after_attachments = (
            self._payload_attachments(payload.data["attachments"])
            if "attachments" in payload.data
            else before_attachments
        )
        before_ids = [item.attachment_id for item in before_attachments]
        after_ids = [item.attachment_id for item in after_attachments]
        if (
            before_content is not None
            and before_content == after_content
            and before_ids == after_ids
        ):
            return None

        author_id, author_name = author
        created_at = before.created_at if before is not None else None
        if self._read_only:
            removed_blobs = await self.cache.read_message_blobs(guild_id, message_id)
        else:
            previous, removed_blobs = await self.cache.update_edit(
                guild_id,
                message_id,
                content=after_content or "",
                attachments=after_attachments,
                author_id=author_id,
                author_name=author_name,
                created_at=created_at,
            )
            updated = CachedMessageSnapshot(
                guild_id,
                channel_id,
                message_id,
                author_id,
                author_name,
                False,
                created_at,
                self._clock(),
                after_content or "",
                after_attachments,
            )
            persisted = previous is not None or await self.cache.store_snapshot(updated)
            if persisted:
                persisted_ids = (
                    {item.attachment_id for item in previous.attachments} if previous else set()
                )
                self._queue_downloads(
                    replace(
                        updated,
                        attachments=tuple(
                            item
                            for item in after_attachments
                            if item.attachment_id not in persisted_ids
                        ),
                    )
                )

        files: list[UploadFileSpec] = []
        removed: list[AttachmentStatusLine] = []
        for item in before_attachments:
            if item.attachment_id in after_ids:
                continue
            file = _upload_spec(item, removed_blobs.get(item.attachment_id))
            removed.append(_status(item, file))
            if file is not None:
                files.append(file)
        embed = render_message_edit_embed(
            channel_id=channel_id,
            message_id=message_id,
            jump_url=f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}",
            before=before_content,
            after=after_content or "",
            author_id=author_id,
            removed=removed,
            added=[
                item.filename for item in after_attachments if item.attachment_id not in before_ids
            ],
            remaining=[
                item.filename for item in after_attachments if item.attachment_id in before_ids
            ],
        )
        return embed, files

    async def _pop(self, guild_id: int, message_id: int) -> PoppedMessage | None:
        if not self._read_only:
            return await self.cache.pop_message(guild_id, message_id)
        snapshot = await self.cache.get_snapshot(guild_id, message_id)
        if snapshot is None:
            return None
        return snapshot, await self.cache.read_message_blobs(guild_id, message_id)

    def _deleted_snapshot(
        self,
        guild_id: int,
        channel_id: int,
        cached: discord.Message | None,
        popped: PoppedMessage | None,
    ) -> CachedMessageSnapshot | None:
        if cached is not None:
            return self._snapshot(cached, guild_id, channel_id)
        return popped[0] if popped is not None else None

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.guild_id is None:
            return
        guild_id, channel_id, message_id = payload.guild_id, payload.channel_id, payload.message_id
        async with self._message_lock(guild_id, message_id):
            destination = await self._destination(self.bot.get_guild(guild_id), channel_id)
            if destination is None:
                return
            await self._wait_for_download(guild_id, message_id)
            popped = await self._pop(guild_id, message_id)
        cached = payload.cached_message
        if (cached is not None and (cached.webhook_id is not None or cached.author.bot)) or (
            popped is not None and popped[0].author_is_bot
        ):
            return
        snapshot = self._deleted_snapshot(guild_id, channel_id, cached, popped)
        blobs = popped[1] if popped is not None else {}
        files: list[UploadFileSpec] = []
        statuses: list[AttachmentStatusLine] = []
        for item in snapshot.attachments if snapshot is not None else ():
            data = blobs.get(item.attachment_id)
            if data is None and cached is not None and item.status == "pending":
                try:
                    data = await self._download_delete_fallback((guild_id, message_id), item)
                except AttachmentDownloadError as error:
                    if error.reason == "too_large":
                        item = replace(item, status="skipped_too_large")
            file = _upload_spec(item, data)
            statuses.append(_status(item, file))
            if file is not None:
                files.append(file)
        embed = render_message_delete_embed(
            channel_id=channel_id,
            message_id=message_id,
            was_cached=snapshot is not None,
            author_id=snapshot.author_id if snapshot is not None else None,
            created_at=snapshot.created_at if snapshot is not None else None,
            content=snapshot.content if snapshot is not None else "",
            attachments=statuses,
        )
        destination = await self._destination(self.bot.get_guild(guild_id), channel_id)
        if destination is not None:
            await self._send_log_with_files(destination, embed, files)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        if payload.guild_id is None:
            return
        guild_id, channel_id = payload.guild_id, payload.channel_id
        destination = await self._destination(self.bot.get_guild(guild_id), channel_id)
        if destination is None:
            return
        pending = [
            task
            for message_id in payload.message_ids
            if (task := self._download_tasks.get((guild_id, message_id))) is not None
        ]
        if pending:
            await asyncio.wait(pending, timeout=INFLIGHT_WAIT_SECONDS)
        cached_messages = {message.id: message for message in payload.cached_messages}
        entries: list[BulkDeleteEntry] = []
        files: list[UploadFileSpec] = []
        omitted = total_bytes = 0
        for message_id in sorted(payload.message_ids):
            async with self._message_lock(guild_id, message_id):
                popped = await self._pop(guild_id, message_id)
            cached = cached_messages.get(message_id)
            if (cached is not None and (cached.webhook_id is not None or cached.author.bot)) or (
                popped is not None and popped[0].author_is_bot
            ):
                continue
            snapshot = self._deleted_snapshot(guild_id, channel_id, cached, popped)
            if snapshot is None:
                entries.append(
                    BulkDeleteEntry(message_id, "Unknown (not cached)", None, "", was_cached=False)
                )
                continue
            entries.append(
                BulkDeleteEntry(
                    message_id,
                    f"{snapshot.author_name or 'Unknown'} ({snapshot.author_id})",
                    snapshot.created_at,
                    snapshot.content,
                    tuple(item.filename for item in snapshot.attachments),
                )
            )
            blobs = popped[1] if popped is not None else {}
            for item in snapshot.attachments:
                file = _upload_spec(item, blobs.get(item.attachment_id))
                if (
                    file is None
                    or len(files) >= MAX_BULK_ATTACHMENTS
                    or total_bytes + len(file.data) > MAX_BULK_ATTACHMENT_BYTES
                ):
                    omitted += 1
                    continue
                files.append(file)
                total_bytes += len(file.data)
        if not entries:
            return
        transcript = format_bulk_delete_transcript(
            guild_id=guild_id, channel_id=channel_id, entries=entries
        )
        embed = render_bulk_delete_embed(
            channel_id=channel_id,
            deleted_count=len(payload.message_ids),
            recovered_count=sum(entry.was_cached for entry in entries),
            recovered_attachment_count=len(files),
            omitted_count=omitted,
        )
        destination = await self._destination(self.bot.get_guild(guild_id), channel_id)
        if destination is not None:
            await self._send_log_with_files(
                destination,
                embed,
                files,
                primary_file=UploadFileSpec("deleted-messages.txt", transcript),
            )

    async def _send_log_with_files(
        self,
        destination: discord.TextChannel,
        embed: discord.Embed,
        files: Sequence[UploadFileSpec],
        *,
        max_batch_bytes: int = MAX_BATCH_PAYLOAD_BYTES,
        primary_file: UploadFileSpec | None = None,
    ) -> None:
        primary_sent = False
        upload_failed = any(len(file.data) > max_batch_bytes for file in files)
        mentions = discord.AllowedMentions.none()
        failure_note = "Some or all attachments could not be uploaded."

        async def send_batch(batch: list[UploadFileSpec]) -> None:
            nonlocal primary_sent, upload_failed
            uploads = [
                discord.File(io.BytesIO(file.data), filename=file.filename) for file in batch
            ]
            try:
                if primary_sent:
                    await destination.send(files=uploads, allowed_mentions=mentions)
                else:
                    await destination.send(embed=embed, files=uploads, allowed_mentions=mentions)
                    primary_sent = True
            except discord.HTTPException as error:
                if error.status == 413 and len(batch) > 1:
                    midpoint = len(batch) // 2
                    await send_batch(batch[:midpoint])
                    await send_batch(batch[midpoint:])
                else:
                    upload_failed = True
                    logger.warning(
                        "Could not upload message log files to channel %s: %s",
                        destination.id,
                        error,
                    )
                    if not primary_sent:
                        await send_text()
            finally:
                for upload in uploads:
                    upload.close()

        async def send_text() -> None:
            nonlocal primary_sent
            if upload_failed:
                room = DISCORD_EMBED_TOTAL_LIMIT - len(embed)
                if room < len(failure_note):
                    embed.remove_field(len(embed.fields) - 1)
                embed.set_footer(text=failure_note)
            await destination.send(embed=embed, allowed_mentions=mentions)
            primary_sent = True

        try:
            if primary_file is not None:
                await send_batch([primary_file])
            for batch in batch_upload_files(
                files, max_files_per_batch=MAX_FILES_PER_MESSAGE, max_batch_bytes=max_batch_bytes
            ):
                await send_batch(batch)
            if not primary_sent:
                await send_text()
            elif upload_failed and embed.footer.text != failure_note:
                await destination.send(failure_note, allowed_mentions=mentions)
        except discord.HTTPException as error:
            logger.warning("Could not send message log to channel %s: %s", destination.id, error)


async def setup(bot: commands.Bot) -> None:
    runtime = require_runtime(bot, "MessageLogsCog")
    await bot.add_cog(
        MessageLogsCog(
            bot,
            runtime.resources,
            runtime.features,
            runtime.message_log_cache,
            settings=runtime.settings,
            clock=runtime.clock,
            protected_channels=runtime.ticket_repository.protected_channel_ids,
        )
    )
