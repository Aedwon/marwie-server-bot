"""Pure Discord message log formatting and upload batching."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import discord

from marwie_bot.features.message_logs.cache import DEFAULT_MAX_ATTACHMENT_BYTES, CachedAttachment
from marwie_bot.shared.formatting import (
    DISCORD_DESCRIPTION_LIMIT,
    DISCORD_EMBED_TOTAL_LIMIT,
    DISCORD_FIELD_NAME_LIMIT,
    DISCORD_FIELD_VALUE_LIMIT,
    DISCORD_FOOTER_LIMIT,
    DISCORD_MAX_FIELDS,
    DISCORD_TITLE_LIMIT,
    discord_timestamp,
    truncate_text,
)

MAX_FILES_PER_MESSAGE = 10
MAX_BATCH_PAYLOAD_BYTES = DEFAULT_MAX_ATTACHMENT_BYTES

_EMPTY = "*(empty)*"
_UNCACHED_DELETE = "*(message was not cached before deletion)*"
_ATTACHMENT_DISPOSITIONS = {
    "re_uploaded": "re-uploaded",
    "too_large": "skipped > 7.5 MiB",
    "disallowed_url": "skipped: disallowed URL",
    "unavailable": "unavailable / not cached",
    "upload_failed": "upload failed",
    "batch_cap": "omitted due to batch cap",
}


@dataclass(frozen=True, slots=True)
class UploadFileSpec:
    filename: str
    data: bytes


@dataclass(frozen=True, slots=True)
class AttachmentStatusLine:
    """A cached attachment and its actual disposition in the log."""

    attachment: CachedAttachment
    disposition: Literal[
        "re_uploaded", "too_large", "disallowed_url", "unavailable", "upload_failed", "batch_cap"
    ]


@dataclass(frozen=True, slots=True)
class BulkDeleteEntry:
    message_id: int
    author_label: str
    created_at: datetime | None
    content: str
    attachment_names: tuple[str, ...] = ()
    was_cached: bool = True


def _add_field(embed: discord.Embed, name: str, value: str) -> None:
    name = truncate_text(name, DISCORD_FIELD_NAME_LIMIT)
    limit = min(DISCORD_FIELD_VALUE_LIMIT, DISCORD_EMBED_TOTAL_LIMIT - len(embed) - len(name))
    if limit > 0 and len(embed.fields) < DISCORD_MAX_FIELDS:
        embed.add_field(name=name, value=truncate_text(value, limit), inline=False)


def _set_note(embed: discord.Embed, note: str | None) -> None:
    limit = min(DISCORD_FOOTER_LIMIT, DISCORD_EMBED_TOTAL_LIMIT - len(embed))
    if note and limit > 0:
        embed.set_footer(text=truncate_text(note, limit))


def _log_embed(title: str, color: discord.Color, channel_id: int | None) -> discord.Embed:
    embed = discord.Embed(title=truncate_text(title, DISCORD_TITLE_LIMIT), color=color)
    _add_field(
        embed, "Channel", f"<#{channel_id}>" if channel_id is not None else "Unknown channel"
    )
    return embed


def _add_message_fields(embed: discord.Embed, author_id: int | None, message_id: int) -> None:
    author = (
        f"<@{author_id}> (ID: {author_id})" if author_id is not None else "Unknown (not cached)"
    )
    _add_field(embed, "Author", author)
    _add_field(embed, "Message ID", str(message_id))


def _attachment_name(filename: str) -> str:
    return truncate_text(discord.utils.escape_markdown(" ".join(filename.splitlines())), 180)


def _attachment_line(status: AttachmentStatusLine) -> str:
    name = _attachment_name(status.attachment.filename)
    return f"{name} ({_ATTACHMENT_DISPOSITIONS[status.disposition]})"


def _add_attachments(embed: discord.Embed, lines: Sequence[str]) -> None:
    if not lines:
        return

    name = "Attachments"
    limit = min(DISCORD_FIELD_VALUE_LIMIT, DISCORD_EMBED_TOTAL_LIMIT - len(embed) - len(name))
    summary = "\n".join(lines)
    if len(summary) > limit:
        shown: list[str] = []
        length = 0
        for index, line in enumerate(lines):
            omitted = f"… {len(lines) - index} more attachments"
            if length + len(line) + 1 + len(omitted) > limit:
                shown.append(omitted)
                break
            shown.append(line)
            length += len(line) + 1
        summary = "\n".join(shown)
    _add_field(embed, name, summary)


def render_message_edit_embed(
    *,
    channel_id: int | None,
    message_id: int,
    jump_url: str,
    before: str | None,
    after: str,
    author_id: int | None = None,
    removed: Sequence[AttachmentStatusLine] = (),
    added: Sequence[str] = (),
    remaining: Sequence[str] = (),
    note: str | None = None,
) -> discord.Embed:
    embed = _log_embed("Message edited", discord.Color.gold(), channel_id)
    _add_message_fields(embed, author_id, message_id)
    _add_field(
        embed, "Before", "*(previous content not cached)*" if before is None else before or _EMPTY
    )
    _add_field(embed, "After", after or _EMPTY)
    if removed or added:
        lines = [f"Removed: {_attachment_line(status)}" for status in removed]
        lines.extend(f"Added: {_attachment_name(filename)}" for filename in added)
        lines.extend(f"Remaining: {_attachment_name(filename)}" for filename in remaining)
        _add_attachments(embed, lines)

    jump_link = f"[Jump to message]({jump_url})"
    if len(jump_link) <= min(DISCORD_DESCRIPTION_LIMIT, DISCORD_EMBED_TOTAL_LIMIT - len(embed)):
        embed.description = jump_link
    _set_note(embed, note)
    return embed


def render_message_delete_embed(
    *,
    channel_id: int | None,
    message_id: int,
    was_cached: bool,
    author_id: int | None = None,
    created_at: datetime | None = None,
    content: str = "",
    attachments: Sequence[AttachmentStatusLine] = (),
    note: str | None = None,
) -> discord.Embed:
    embed = _log_embed("Message deleted", discord.Color.red(), channel_id)
    _add_message_fields(embed, author_id, message_id)
    if created_at is not None:
        _add_field(embed, "Original Sent", discord_timestamp(created_at, "f"))
    _add_field(embed, "Content", (content or _EMPTY) if was_cached else _UNCACHED_DELETE)
    _add_attachments(embed, [_attachment_line(status) for status in attachments])
    _set_note(embed, note)
    return embed


def render_bulk_delete_embed(
    *,
    channel_id: int | None,
    deleted_count: int,
    recovered_count: int,
    recovered_attachment_count: int = 0,
    omitted_count: int = 0,
    note: str | None = None,
) -> discord.Embed:
    embed = _log_embed("Bulk message delete", discord.Color.dark_red(), channel_id)
    _add_field(embed, "Deleted", str(deleted_count))
    _add_field(embed, "Recovered", f"{recovered_count} / {deleted_count}")
    attachments = f"Recovered attachments: {recovered_attachment_count}"
    if omitted_count:
        attachments += f"\n{omitted_count} omitted (unavailable or over upload limits)"
    _add_field(embed, "Attachments", attachments)
    _set_note(embed, note)
    return embed


def _entry_time(entry: BulkDeleteEntry) -> datetime:
    if entry.created_at is None:
        return discord.utils.snowflake_time(entry.message_id)
    if entry.created_at.utcoffset() is None:
        return entry.created_at.replace(tzinfo=UTC)
    return entry.created_at.astimezone(UTC)


def format_bulk_delete_transcript(
    *, guild_id: int, channel_id: int, entries: Sequence[BulkDeleteEntry]
) -> bytes:
    lines = [
        f"Guild: {guild_id}",
        f"Channel: {channel_id}",
        f"Deleted: {len(entries)}",
        f"Recovered: {sum(entry.was_cached for entry in entries)}",
    ]
    for entry in sorted(entries, key=lambda entry: (_entry_time(entry), entry.message_id)):
        sent = "unknown-time"
        if entry.created_at is not None:
            sent = _entry_time(entry).isoformat().replace("+00:00", "Z")
        lines.extend(
            (
                "",
                f"[{sent}] Message ID: {entry.message_id}",
                f"Author: {entry.author_label}",
                (entry.content or _EMPTY) if entry.was_cached else _UNCACHED_DELETE,
            )
        )
        if entry.attachment_names:
            lines.append("Attachments: " + ", ".join(entry.attachment_names))
    transcript = ("\n".join(lines) + "\n").encode("utf-8")
    if len(transcript) <= MAX_BATCH_PAYLOAD_BYTES:
        return transcript
    notice = b"\n\n[Transcript truncated to fit the upload limit.]\n"
    prefix = transcript[: MAX_BATCH_PAYLOAD_BYTES - len(notice)]
    return prefix.decode("utf-8", errors="ignore").encode("utf-8") + notice


def batch_upload_files(
    files: Sequence[UploadFileSpec],
    *,
    max_files_per_batch: int = MAX_FILES_PER_MESSAGE,
    max_batch_bytes: int = MAX_BATCH_PAYLOAD_BYTES,
) -> list[list[UploadFileSpec]]:
    if max_files_per_batch < 1 or max_batch_bytes < 1:
        raise ValueError("Upload batch limits must be at least 1.")

    batches: list[list[UploadFileSpec]] = []
    batch: list[UploadFileSpec] = []
    batch_bytes = 0
    for file in files:
        file_bytes = len(file.data)
        if file_bytes > max_batch_bytes:
            continue
        if len(batch) == max_files_per_batch or batch_bytes + file_bytes > max_batch_bytes:
            batches.append(batch)
            batch = []
            batch_bytes = 0
        batch.append(file)
        batch_bytes += file_bytes
    if batch:
        batches.append(batch)
    return batches
