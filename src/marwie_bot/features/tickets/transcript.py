from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

import discord

MAX_CAPTURE_BYTES = 64 * 1024 * 1024
MAX_PARTS = 128


class TranscriptCaptureError(ValueError):
    """Capture cannot be represented safely within the export limits."""


@dataclass(frozen=True, slots=True)
class TranscriptCapture:
    parts: tuple[bytes, ...]
    count: int
    coverage: str


async def capture_boundary(channel: discord.TextChannel) -> int:
    async for message in channel.history(limit=1):
        return message.id
    return 0


def render_message(message: discord.Message) -> tuple[str, bool]:
    content = message.content
    complete = isinstance(content, str)
    lines = [
        f"[{message.created_at.isoformat()}] Message {message.id} | Author {message.author} ({message.author.id})",
        content if complete and content else "[no text content available]",
    ]
    reference = message.reference
    if reference is not None:
        lines.append(f"Reply to message {reference.message_id} in channel {reference.channel_id}")
    if (
        getattr(message, "message_snapshots", ())
        or getattr(getattr(reference, "type", None), "name", None) == "forward"
    ):
        lines.append(
            "Forwarded snapshot not included in this export; preserve the original message manually."
        )
        complete = False
    for attachment in message.attachments:
        lines.append(
            "Attachment: "
            + json.dumps(
                {
                    "id": attachment.id,
                    "filename": attachment.filename,
                    "size": attachment.size,
                    "url": attachment.url,
                },
                ensure_ascii=False,
            )
        )
    for embed in message.embeds:
        lines.append("Embed: " + json.dumps(embed.to_dict(), ensure_ascii=False, sort_keys=True))
    for sticker in message.stickers:
        lines.append(f"Sticker: {sticker.name} ({sticker.id})")
    return "\n".join(lines) + "\n\n", complete


async def capture_transcript(
    channel: discord.TextChannel,
    ticket_id: int,
    boundary: int,
    *,
    content_available: bool,
    part_limit: int,
) -> TranscriptCapture:
    if part_limit < 1024:
        raise TranscriptCaptureError("Upload limit too small.")
    parts: list[bytes] = []
    chunk = bytearray()
    total = 0

    def append(text: str) -> None:
        nonlocal total
        # Split only at UTF-8 character boundaries; no message or line is discarded.
        for character in text:
            encoded = character.encode("utf-8", errors="replace")
            if len(chunk) + len(encoded) > part_limit:
                parts.append(bytes(chunk))
                chunk.clear()
            chunk.extend(encoded)
            total += len(encoded)
            if total > MAX_CAPTURE_BYTES or len(parts) >= MAX_PARTS:
                raise TranscriptCaptureError("Capture exceeds safe export capacity.")

    append(
        f"Ticket #{ticket_id} | channel {channel.id} | capture boundary {boundary}\n"
        "Retrievable channel history only. Related threads and deleted messages may be absent.\n"
        "Attachments are metadata and URLs, not preserved file bytes; links may expire.\n"
        "Compare with current history and save needed attachments before manual deletion.\n\n"
    )
    count, previous = 0, 0
    complete = content_available
    if boundary:
        async for message in channel.history(
            limit=None, oldest_first=True, before=discord.Object(boundary + 1)
        ):
            if not previous < message.id <= boundary:
                raise TranscriptCaptureError(
                    "History order or capture boundary could not be verified."
                )
            rendered, available = render_message(message)
            append(rendered)
            complete = complete and available
            previous = message.id
            count += 1
        complete = complete and previous == boundary
    append(
        f"\nCapture ended. Messages: {count}; coverage: {'complete' if complete else 'incomplete'}.\n"
    )
    if chunk:
        parts.append(bytes(chunk))
    return TranscriptCapture(tuple(parts), count, "complete" if complete else "incomplete")


def manifest(capture: TranscriptCapture, ticket_id: int, export_id: int) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for index, part in enumerate(capture.parts, 1):
        digest = hashlib.sha256(part).hexdigest()
        result.append(
            {
                "part": index,
                "filename": f"ticket-{ticket_id}-export-{export_id}-{index:03d}-{digest[:12]}.txt",
                "size": len(part),
                "sha256": digest,
            }
        )
    return result
